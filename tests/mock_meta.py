"""Fake Meta Graph API (Facebook Login, Pages, Instagram content publishing) on 127.0.0.1. Never connects out."""

import json
import secrets
import threading
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlsplit

APP = ("1234567890", "meta-app-secret")
VERSION = "v27.0"
ALL_SCOPES = {"pages_show_list", "pages_read_engagement", "pages_manage_posts", "instagram_basic", "instagram_content_publish"}


class MockMeta:
	"""pages: list of (id, name, ig id or None). deny: permissions the user declines. mode: "ok" | "drop" | "expired"."""

	def __init__(self, pages=(("111", "Anna <Page>", "999"),), deny=(), mode="ok"):
		self.pages = list(pages)
		self.deny = set(deny)
		self.mode = mode
		self.codes = {}
		self.user_tokens = set()
		self.page_tokens = {}
		self.calls = []
		self.feed = []
		self.photos = []
		self.containers = {}
		self.published = []
		self.revoked = 0
		self.configs = {"777": ALL_SCOPES, "778": {"pages_show_list", "pages_read_engagement"}}
		server = self

		class Handler(BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_GET(self):
				server.handle(self, "GET")

			def do_POST(self):
				server.handle(self, "POST")

			def do_DELETE(self):
				server.handle(self, "DELETE")

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
		threading.Thread(target=self.server.serve_forever, daemon=True).start()

	def close(self):
		self.server.shutdown()
		self.server.server_close()

	def authorize(self, url):
		parts = urlsplit(url)
		assert parts.path == f"/{VERSION}/dialog/oauth", parts.path
		query = {k: v[0] for k, v in parse_qs(parts.query).items()}
		assert query["client_id"] == APP[0]
		code = secrets.token_urlsafe(8)
		if "config_id" in query:
			assert "scope" not in query
			scopes = set(self.configs[query["config_id"]])
		else:
			scopes = set(query["scope"].split(","))
		self.codes[code] = (query["redirect_uri"], scopes)
		return f"{query['redirect_uri']}?code={code}&state={query['state']}"

	def reply(self, handler, status, body):
		raw = json.dumps(body).encode()
		handler.send_response(status)
		handler.send_header("Content-Type", "application/json")
		handler.send_header("Content-Length", str(len(raw)))
		handler.end_headers()
		handler.wfile.write(raw)

	def error(self, handler, code, message, status=400):
		return self.reply(handler, status, {"error": {"message": message, "type": "OAuthException", "code": code}})

	def handle(self, handler, method):
		length = int(handler.headers.get("Content-Length") or 0)
		raw = handler.rfile.read(length)
		parts = urlsplit(handler.path)
		fields = {k: v[0] for k, v in parse_qs(parts.query).items()}
		files = {}
		content_type = handler.headers.get("Content-Type", "")
		if content_type.startswith("multipart/form-data"):
			message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + raw)
			for part in message.iter_parts():
				name = part.get_param("name", header="content-disposition")
				if part.get_filename() is not None:
					files[name] = (part.get_filename(), part.get_content_type(), part.get_payload(decode=True))
				else:
					fields[name] = part.get_payload(decode=True).decode()
		elif raw:
			fields.update({k: v[0] for k, v in parse_qs(raw.decode()).items()})
		assert parts.path.startswith(f"/{VERSION}/"), parts.path
		path = parts.path[len(VERSION) + 1:]
		self.calls.append((method, path, {k: v for k, v in fields.items() if k != "access_token"}, files))
		if path == "/oauth/access_token":
			if (fields.get("client_id"), fields.get("client_secret")) != APP:
				return self.error(handler, 1, "bad app")
			if fields.get("grant_type") == "fb_exchange_token":
				if fields.get("fb_exchange_token") not in self.user_tokens:
					return self.error(handler, 190, "bad token")
				token = "long-" + secrets.token_urlsafe(8)
				self.user_tokens.add(token)
				self.granted = self.granted_short
				return self.reply(handler, 200, {"access_token": token, "token_type": "bearer", "expires_in": 5183944})
			redirect, scopes = self.codes.pop(fields.get("code"), (None, None))
			if redirect != fields.get("redirect_uri"):
				return self.error(handler, 100, "Invalid verification code format.")
			token = "short-" + secrets.token_urlsafe(8)
			self.user_tokens.add(token)
			self.granted_short = scopes - self.deny
			return self.reply(handler, 200, {"access_token": token, "token_type": "bearer", "expires_in": 5000})
		token = fields.get("access_token", "")
		if self.mode == "expired" or (token not in self.user_tokens and token not in self.page_tokens):
			return self.error(handler, 190, "Error validating access token: Session has expired")
		if path == "/me/permissions" and method == "DELETE":
			self.revoked += 1
			return self.reply(handler, 200, {"success": True})
		if path == "/me/permissions":
			return self.reply(handler, 200, {"data": [{"permission": p, "status": "granted"} for p in sorted(self.granted)]
				+ [{"permission": p, "status": "declined"} for p in sorted(self.deny)]})
		if path == "/me":
			return self.reply(handler, 200, {"id": "555", "name": "Anna Test"})
		if path == "/me/accounts":
			data = []
			for page_id, name, ig in self.pages:
				page_token = f"page-{page_id}-" + secrets.token_urlsafe(6)
				self.page_tokens[page_token] = page_id
				item = {"id": page_id, "name": name, "access_token": page_token}
				if ig:
					item["instagram_business_account"] = {"id": ig, "username": "anna_test"}
				data.append(item)
			return self.reply(handler, 200, {"data": data})
		fields = {k: v for k, v in fields.items() if k != "access_token"}
		owner = self.page_tokens.get(token)
		segments = path.strip("/").split("/")
		if owner is None:
			return self.error(handler, 200, "needs a Page token", 403)
		pages = {p[0]: p for p in self.pages}
		igs = {p[2]: p for p in self.pages if p[2]}
		if method == "POST" and self.mode == "drop" and segments[-1] in ("feed", "photos", "media_publish") and fields.get("published") != "false":
			handler.close_connection = True
			handler.connection.close()
			return
		if len(segments) == 1 and method == "GET":
			key = segments[0]
			if key in pages:
				return self.reply(handler, 200, {"id": key, "name": pages[key][1]})
			if key in self.containers:
				container = self.containers[key]
				container["polls"] += 1
				return self.reply(handler, 200, {"status_code": "FINISHED" if container["polls"] > 1 else "IN_PROGRESS"})
			if key in igs:
				return self.reply(handler, 200, {"id": key, "username": "anna_test"})
			if key.startswith("ig-media-"):
				return self.reply(handler, 200, {"permalink": f"https://www.instagram.com/p/{key[9:]}/"})
		if len(segments) == 2 and segments[0] in pages and method == "POST":
			if pages[segments[0]][0] != owner:
				return self.error(handler, 200, "wrong Page token", 403)
			if segments[1] == "feed":
				self.feed.append(fields)
				return self.reply(handler, 200, {"id": f"{owner}_{len(self.feed)}0001"})
			if segments[1] == "photos":
				self.photos.append((fields, files))
				photo_id = f"photo{len(self.photos)}"
				result = {"id": photo_id}
				if fields.get("published") != "false":
					result["post_id"] = f"{owner}_{len(self.photos)}0002"
				return self.reply(handler, 200, result)
			if segments[1] == "videos":
				self.photos.append((fields, files))
				return self.reply(handler, 200, {"id": f"video{len(self.photos)}"})
		if len(segments) == 2 and segments[0] in igs and method == "POST":
			if igs[segments[0]][0] != owner:
				return self.error(handler, 200, "wrong Page token", 403)
			if segments[1] == "media":
				if fields.get("media_type") == "CAROUSEL":
					children = fields["children"].split(",")
					assert all(c in self.containers for c in children)
				elif not (fields.get("image_url") or fields.get("video_url")):
					return self.error(handler, 100, "image_url required")
				container = f"c{len(self.containers) + 1}"
				self.containers[container] = {"fields": fields, "polls": 0}
				return self.reply(handler, 200, {"id": container})
			if segments[1] == "media_publish":
				container = self.containers.get(fields.get("creation_id"))
				if not container or container["polls"] < 2:
					return self.error(handler, 9007, "Media ID is not available")
				self.published.append(container["fields"])
				return self.reply(handler, 200, {"id": f"ig-media-{len(self.published)}"})
		return self.error(handler, 100, f"Unsupported request {method} {path}")
