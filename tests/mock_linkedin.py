"""Fake LinkedIn (OAuth, userinfo, Images, Videos, Posts) on 127.0.0.1. Never connects anywhere."""

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlsplit

CLIENT = ("li-client-id", "li-client-secret")


class MockLinkedIn:
	"""mode: "ok" | "old_version" | "drop" (closes the connection after reading a post) | "no_share" (scope)."""

	def __init__(self, mode="ok", expires_in=5184000):
		self.mode = mode
		self.expires_in = expires_in
		self.codes = {}
		self.tokens = set()
		self.posts = []
		self.images = {}
		self.videos = {}
		self.uploads = {}
		self.revoked = []
		self.versions = set()
		server = self

		class Handler(BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_GET(self):
				server.handle(self, "GET")

			def do_POST(self):
				server.handle(self, "POST")

			def do_PUT(self):
				server.handle(self, "PUT")

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
		threading.Thread(target=self.server.serve_forever, daemon=True).start()

	def close(self):
		self.server.shutdown()
		self.server.server_close()

	def authorize(self, url):
		"""What the browser does at LinkedIn: returns the callback address with code and state."""
		query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
		assert query["client_id"] == CLIENT[0] and query["response_type"] == "code"
		assert set(query["scope"].split()) == {"openid", "profile", "w_member_social"}
		code = secrets.token_urlsafe(8)
		self.codes[code] = query["redirect_uri"]
		return f"{query['redirect_uri']}?code={code}&state={query['state']}"

	def reply(self, handler, status, body, headers=()):
		raw = json.dumps(body).encode() if body is not None else b""
		handler.send_response(status)
		handler.send_header("Content-Type", "application/json")
		handler.send_header("Content-Length", str(len(raw)))
		for name, value in headers:
			handler.send_header(name, value)
		handler.end_headers()
		handler.wfile.write(raw)

	def handle(self, handler, method):
		length = int(handler.headers.get("Content-Length") or 0)
		raw = handler.rfile.read(length)
		parts = urlsplit(handler.path)
		path = parts.path
		if path == "/oauth/v2/accessToken":
			form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
			redirect = self.codes.pop(form.get("code"), None)
			if (form.get("client_id"), form.get("client_secret")) != CLIENT or redirect != form.get("redirect_uri"):
				return self.reply(handler, 400, {"error": "invalid_request", "error_description": "bad <b>code</b>"})
			token = secrets.token_urlsafe(16)
			self.tokens.add(token)
			scope = "openid,profile" if self.mode == "no_share" else "openid,profile,w_member_social"
			return self.reply(handler, 200, {"access_token": token, "expires_in": self.expires_in, "scope": scope})
		if path == "/oauth/v2/revoke":
			self.revoked.append(parse_qs(raw.decode()).get("token", [""])[0])
			return self.reply(handler, 200, {})
		if path.startswith("/upload/") and method == "PUT":
			self.uploads[path] = raw
			return self.reply(handler, 201, None, [("ETag", f"etag-{path.rsplit('/', 1)[-1]}")])
		auth = handler.headers.get("Authorization", "")
		if not auth.startswith("Bearer ") or auth[7:] not in self.tokens:
			return self.reply(handler, 401, {"message": "Invalid access token", "status": 401})
		if path == "/v2/userinfo":
			return self.reply(handler, 200, {"sub": "782bbtaQ", "name": "Anna <Test>", "given_name": "Anna"})
		version = handler.headers.get("Linkedin-Version")
		if handler.headers.get("X-Restli-Protocol-Version") != "2.0.0" or not version:
			return self.reply(handler, 400, {"message": "missing headers"})
		self.versions.add(version)
		if self.mode == "old_version":
			return self.reply(handler, 426, {"message": "Requested version 202611 is not active", "status": 426})
		body = json.loads(raw) if raw else {}
		if path == "/rest/images" and parts.query == "action=initializeUpload":
			urn = f"urn:li:image:C4E{len(self.images)}"
			self.images[urn] = f"/upload/img{len(self.images)}"
			return self.reply(handler, 200, {"value": {"uploadUrl": self.url + self.images[urn], "image": urn}})
		if path == "/rest/videos" and parts.query == "action=initializeUpload":
			size = body["initializeUploadRequest"]["fileSizeBytes"]
			urn = f"urn:li:video:D5F{len(self.videos)}"
			instructions = []
			for n, first in enumerate(range(0, size, 4194304)):
				instructions.append({"firstByte": first, "lastByte": min(size, first + 4194304) - 1,
					"uploadUrl": f"{self.url}/upload/vid{len(self.videos)}-{n}"})
			self.videos[urn] = {"size": size, "parts": len(instructions), "status": "WAITING_UPLOAD", "polls": 0}
			return self.reply(handler, 200, {"value": {"video": urn, "uploadInstructions": instructions, "uploadToken": "tok"}})
		if path == "/rest/videos" and parts.query == "action=finalizeUpload":
			req = body["finalizeUploadRequest"]
			video = self.videos[req["video"]]
			expected = [f"etag-vid{list(self.videos).index(req['video'])}-{n}" for n in range(video["parts"])]
			if req["uploadedPartIds"] != expected:
				return self.reply(handler, 400, {"message": "wrong parts"})
			video["status"] = "PROCESSING"
			return self.reply(handler, 200, {})
		if path.startswith("/rest/videos/") and method == "GET":
			urn = path.rsplit("/", 1)[-1].replace("%3A", ":")
			video = self.videos[urn]
			video["polls"] += 1
			if video["polls"] >= 2:
				video["status"] = "AVAILABLE"
			return self.reply(handler, 200, {"status": video["status"]})
		if path == "/rest/posts" and method == "POST":
			if self.mode == "drop":
				handler.close_connection = True
				handler.connection.close()
				return
			self.posts.append(body)
			urn = f"urn:li:share:68447855235931{len(self.posts)}"
			return self.reply(handler, 201, None, [("x-restli-id", urn)])
		return self.reply(handler, 404, {"message": "not found"})
