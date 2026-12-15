"""Telegram channels and groups through a bot (Telegram Bot API, core.telegram.org/bots/api, read 2026-12-14).

The account is a bot token (from @BotFather) and a chat: "@channelname" or a numeric id such as -1001234567890.
The bot must be an administrator of the channel allowed to post messages ("Post messages").
- Text: sendMessage, 1-4096 characters. Link: added on its own line, Telegram shows a preview.
- Media: sendPhoto (10 MB), sendVideo / sendAnimation (50 MB) with a caption of up to 1024 characters, or
  sendMediaGroup for 2-10 photos and videos. A longer text is sent as a second message after the media.
  Telegram has no upload without posting, so the files are sent with the post (media_at_send).
- Free: no cost. Flood control: 429 with parameters.retry_after.
"""

import http.client
import json
import re
import ssl
import uuid
from urllib.parse import urlsplit

from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError

DEFAULT_API = "https://api.telegram.org"
TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")    # it becomes part of the address: nothing else may be in it
MAX_TEXT = 4096
MAX_CAPTION = 1024
MB = 1024 * 1024
LIMITS = {"image": 10 * MB, "gif": 50 * MB, "video": 50 * MB}
MAX_GROUP = 10
MAX_RESPONSE = 256 * 1024
SEND_METHODS = ("sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendMediaGroup")


def short(text, limit=300):
	text = "".join(ch if ch.isprintable() else " " for ch in str(text))
	return text if len(text) <= limit else text[: limit - 1] + "…"


class Telegram(Platform):
	id = "telegram"
	title = "Telegram"
	max_length = MAX_TEXT
	media_support = True
	media_at_send = True
	fields = (
		Field("bot_token", "Bot token", secret=True, required=True,
			help="From @BotFather (/newbot), e.g. 123456:ABC-DEF…. Add the bot to the channel as an administrator "
				"allowed to post messages."),
		Field("chat_id", "Channel or group", required=True,
			help="@channelname for a public channel, or the numeric id (e.g. -1001234567890) of a private one."),
		Field("link_preview", "Show a preview of the link", type="boolean", default=True),
		Field("silent", "Send without notification sound", type="boolean", default=False),
		Field("api_base", "API address", default=DEFAULT_API, advanced=True,
			help="Only for a local Bot API server or tests."),
	)

	# Settings

	def _api(self):
		return str(self.setting("api_base") or DEFAULT_API).rstrip("/")

	def _chat(self):
		return str(self.setting("chat_id") or "").strip()

	def validate(self):
		if not TOKEN.fullmatch(str(self.setting("bot_token") or "")):
			raise ConfigError("the bot token looks wrong: it has the form 123456:ABC-DEF… (from @BotFather)")
		chat = self._chat()
		if not chat:
			raise ConfigError("enter the channel (@channelname or a numeric id)")
		if not (chat.startswith("@") and len(chat) > 5) and not chat.lstrip("-").isdigit():
			raise ConfigError("the channel is @channelname or a numeric id such as -1001234567890")
		api = urlsplit(self._api())
		if api.scheme != "https" and api.hostname not in ("127.0.0.1", "localhost"):
			raise ConfigError("the API address must start with https://")

	def identify(self):
		return self._chat()

	def profile_url(self):
		chat = self._chat()
		return f"https://t.me/{chat[1:]}" if chat.startswith("@") else ""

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
			warnings.append(f"too long for Telegram: {len(full)} of {MAX_TEXT}")
		return {"ok": len(full) <= MAX_TEXT, "length": len(full), "max_length": MAX_TEXT, "warnings": warnings}

	def prepare(self, text, link=None, media=None):
		self.validate()
		full = self._text(text, link)
		result = self.check(text, link)
		if not result["ok"] and not (media and not full):
			raise PermanentError("; ".join(result["warnings"]))
		return {"text": full, "media": list(media or [])}

	# Media: checked before posting, sent with the post

	def check_media(self, sources):
		if not sources:
			return []
		for source in sources:
			name = short(source.info.get("filename") or source.url or "file", 80)
			kind = source.kind
			if not kind:
				raise PermanentError(f"Telegram cannot post {name} ({short(source.info.get('content_type', '?'), 40)})")
			size = source.info.get("size")
			if size and size > LIMITS[kind]:
				raise PermanentError(f"{name} is larger than a bot may send as {kind} ({LIMITS[kind] // MB} MB)")
		if len(sources) > MAX_GROUP:
			raise PermanentError(f"Telegram takes at most {MAX_GROUP} images or videos per post")
		if len(sources) > 1 and any(s.kind == "gif" for s in sources):
			raise PermanentError("Telegram sends a GIF only on its own, not together with other files")
		return []

	def dry_media(self, sources):
		self.check_media(sources)
		return [{"index": i, "kind": s.kind, "name": short(s.info.get("filename") or s.url or "file", 80)}
			for i, s in enumerate(sources)]

	def upload_media(self, sources):
		for source in sources:
			source.fetch()
		return self.dry_media(sources)

	# Sending

	def send(self, payload, media=None):
		self.validate()
		text = payload["text"]
		common = {"chat_id": self._chat()}
		if self.setting("silent"):
			common["disable_notification"] = True
		if not payload.get("media"):
			message = self._call("sendMessage", dict(common, text=text,
				link_preview_options={"is_disabled": not self.setting("link_preview")}))
			return self._result(message, {"messages": 1})
		if not media or len(media) != len(payload["media"]):
			raise PermanentError("the files of this post are not available any more")
		for source in media:
			source.fetch()
		caption = text if len(text) <= MAX_CAPTION else ""
		if len(media) == 1:
			source = media[0]
			method, field = {"image": ("sendPhoto", "photo"), "gif": ("sendAnimation", "animation"),
				"video": ("sendVideo", "video")}[source.kind]
			fields = dict(common)
			if caption:
				fields["caption"] = caption
			first = self._call(method, fields, files=[(field, source)])
		else:
			items = []
			for i, source in enumerate(media):
				item = {"type": "photo" if source.kind == "image" else "video", "media": f"attach://file{i}"}
				if i == 0 and caption:
					item["caption"] = caption
				items.append(item)
			fields = dict(common, media=items)
			first = self._call("sendMediaGroup", fields, files=[(f"file{i}", s) for i, s in enumerate(media)])
			first = first[0] if isinstance(first, list) and first else first
		details = {"messages": len(media) if len(media) > 1 else 1}
		if text and not caption:
			try:
				self._call("sendMessage", dict(common, text=text,
					link_preview_options={"is_disabled": not self.setting("link_preview")}))
				details["messages"] += 1
			except (PermanentError, TemporaryError) as exc:
				raise UnknownOutcomeError(
					f"the images or videos were posted, but the text after them was not ({exc}): post the text by hand",
					{"posted": self._result(first, details)["url"]}) from None
		return self._result(first, details)

	def _result(self, message, details):
		message = message if isinstance(message, dict) else {}
		message_id = message.get("message_id")
		chat = message.get("chat") or {}
		url = ""
		if message_id:
			if chat.get("username"):
				url = f"https://t.me/{short(chat['username'], 64)}/{message_id}"
			elif str(chat.get("id", "")).startswith("-100"):
				url = f"https://t.me/c/{str(chat['id'])[4:]}/{message_id}"
		return {"remote_id": str(message_id or ""), "url": url, "details": details}

	def test_connection(self):
		self.validate()
		me = self._call("getMe", {})
		bot = f"@{short(me.get('username', ''), 64)}"
		try:
			chat = self._call("getChat", {"chat_id": self._chat()})
			member = self._call("getChatMember", {"chat_id": self._chat(), "user_id": me.get("id")})
		except PermanentError as exc:
			return {"ok": False, "message": f"bot {bot} works, but it cannot see the channel: {exc}"}
		name = short(chat.get("title") or chat.get("username") or self._chat(), 80)
		status = member.get("status")
		if chat.get("type") == "channel" and not (status == "creator" or member.get("can_post_messages")):
			return {"ok": False, "message": f"bot {bot} is in {name} but may not post: make it an administrator "
				f"with \"Post messages\""}
		if status in ("left", "kicked"):
			return {"ok": False, "message": f"bot {bot} is not a member of {name}"}
		return {"ok": True, "message": f"bot {bot} can post to {name}"}

	# HTTP

	def _call(self, method, fields, files=()):
		"""Bot API call: JSON body, or multipart/form-data with files [(field name, MediaSource)]."""
		token = str(self.setting("bot_token") or "")
		url = urlsplit(f"{self._api()}/bot{token}/{method}")
		if files:
			boundary = uuid.uuid4().hex
			head = []
			for name, value in fields.items():
				value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, bool)) else str(value)
				head.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))
			parts = [b"".join(head)]
			for name, source in files:
				filename = short(source.info.get("filename") or "file", 100).replace('"', "")
				parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
					f"Content-Type: {source.info.get('content_type') or 'application/octet-stream'}\r\n\r\n").encode("utf-8"))
				parts.append(source)
				parts.append(b"\r\n")
			parts.append(f"--{boundary}--\r\n".encode())
			length = sum(len(p) if isinstance(p, bytes) else p.info["size"] for p in parts)
			headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(length)}
		else:
			parts = [json.dumps(fields, ensure_ascii=False).encode("utf-8")]
			headers = {"Content-Type": "application/json", "Content-Length": str(len(parts[0]))}
		headers["User-Agent"] = "Products.SocialPublisher"
		timeout = max(self.timeout, 120) if files else self.timeout
		if url.scheme == "https":
			conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=timeout, context=ssl.create_default_context())
		else:
			conn = http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)
		sending = method in SEND_METHODS
		try:
			try:
				conn.putrequest("POST", url.path)
				for name, value in headers.items():
					conn.putheader(name, value)
				conn.endheaders()
				for part in parts:
					if isinstance(part, bytes):
						conn.send(part)
					else:
						stream = part.open()
						while chunk := stream.read(256 * 1024):
							conn.send(chunk)
			except (OSError, http.client.HTTPException) as exc:
				if sending and files:
					raise UnknownOutcomeError(f"the upload broke off ({short(exc, 120)}): check the channel") from None
				raise TemporaryError(f"could not reach Telegram: {short(exc, 120)}") from None
			try:
				response = conn.getresponse()
				status = response.status
				content = response.read(MAX_RESPONSE)
			except (OSError, http.client.HTTPException) as exc:
				if sending:
					raise UnknownOutcomeError(f"no answer after sending ({short(exc, 120)}): check the channel") from None
				raise TemporaryError(f"no answer from Telegram: {short(exc, 120)}") from None
		finally:
			conn.close()
		try:
			data = json.loads(content.decode("utf-8"))
		except (UnicodeDecodeError, ValueError):
			data = {}
		if isinstance(data, dict) and data.get("ok"):
			return data.get("result")
		data = data if isinstance(data, dict) else {}
		code = data.get("error_code") or status
		detail = short(data.get("description") or f"HTTP {status}", 200)
		details = {"status": code, "detail": detail}
		if code == 429:
			retry = (data.get("parameters") or {}).get("retry_after")
			details["retry_after"] = retry
			raise TemporaryError(f"Telegram flood control: wait {retry} seconds ({detail})", details)
		if code == 401 or code == 404 and method == "getMe":
			raise ConfigError(f"Telegram refused the bot token ({detail}): copy it again from @BotFather", details)
		if isinstance(code, int) and code >= 500:
			raise TemporaryError(f"Telegram server error {code}: {detail}", details)
		raise PermanentError(f"Telegram refused ({code}): {detail}", details)
