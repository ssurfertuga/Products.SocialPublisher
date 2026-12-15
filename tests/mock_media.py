"""Fake servers on 127.0.0.1 for media tests: a web server serving files, and a Blossom media server (BUD-02 PUT
/upload with a signed kind 24242 authorization). Never connect anywhere."""

import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

from Products.SocialPublisher.lib import bip340
from Products.SocialPublisher.platforms.nostr import event_id

PNG = (
	b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
	b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _Server:
	def __init__(self):
		server = self

		class Handler(BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_GET(self):
				server.handle(self, "GET")

			def do_PUT(self):
				server.handle(self, "PUT")

			def do_HEAD(self):
				server.handle(self, "HEAD")

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
		self.thread.start()

	def close(self):
		self.server.shutdown()
		self.server.server_close()

	def reply(self, handler, status, body, content_type="application/json", headers=()):
		raw = body if isinstance(body, bytes) else json.dumps(body).encode()
		handler.send_response(status)
		handler.send_header("Content-Type", content_type)
		handler.send_header("Content-Length", str(len(raw)))
		for name, value in headers:
			handler.send_header(name, value)
		handler.end_headers()
		handler.wfile.write(raw)


class FileServer(_Server):
	"""Serves files[path] = (content type, bytes); /redirect → /photo.png; anything else 404."""

	def __init__(self, files=None):
		self.files = dict(files or {"/photo.png": ("image/png", PNG)})
		self.gets = []
		super().__init__()

	def handle(self, handler, method):
		self.gets.append(handler.path)
		if handler.path == "/redirect":
			return self.reply(handler, 302, b"", headers=[("Location", "/photo.png")])
		if handler.path not in self.files:
			return self.reply(handler, 404, b"not found", "text/plain")
		content_type, data = self.files[handler.path]
		return self.reply(handler, 200, data, content_type)


class Blossom(_Server):
	"""PUT /upload: checks the Nostr authorization like BUD-02/BUD-11 describe, stores, returns a blob descriptor."""

	def __init__(self, reject=None, max_size=None):
		self.reject = reject       # None, or (status, reason) for every upload
		self.max_size = max_size   # preflight (HEAD /upload) refuses larger files with 413
		self.blobs = {}
		self.auth_events = []
		self.methods = []
		super().__init__()

	def handle(self, handler, method):
		self.methods.append(method)
		if method == "HEAD":
			size = int(handler.headers.get("X-Content-Length") or 0)
			if self.max_size is not None and size > self.max_size:
				handler.send_response(413)
				handler.send_header("X-Reason", "File too large")
				handler.end_headers()
				return
			handler.send_response(200)
			handler.end_headers()
			return
		if method == "GET":
			sha = handler.path.strip("/").split(".")[0]
			if sha in self.blobs:
				return self.reply(handler, 200, self.blobs[sha][1], self.blobs[sha][0])
			return self.reply(handler, 404, b"", "text/plain")
		length = int(handler.headers.get("Content-Length") or 0)
		data = handler.rfile.read(length)
		if self.reject:
			return self.reply(handler, self.reject[0], b"", "text/plain", [("X-Reason", self.reject[1])])
		header = handler.headers.get("Authorization", "")
		try:
			event = json.loads(base64.b64decode(header[len("Nostr "):]))
		except Exception:
			return self.reply(handler, 401, b"", "text/plain", [("X-Reason", "bad authorization")])
		self.auth_events.append(event)
		sha = hashlib.sha256(data).hexdigest()
		tags = {t[0]: t[1] for t in event.get("tags", [])}
		valid = (
			event.get("kind") == 24242
			and event_id(event) == event.get("id")
			and bip340.verify(bytes.fromhex(event["pubkey"]), bytes.fromhex(event["id"]), bytes.fromhex(event["sig"]))
			and tags.get("t") == "upload"
			and tags.get("x") == sha
			and int(tags.get("expiration", 0)) > time.time()
			and event.get("created_at", 0) <= time.time()
			and handler.headers.get("X-SHA-256") == sha
		)
		if not valid:
			return self.reply(handler, 401, b"", "text/plain", [("X-Reason", "authorization not valid")])
		content_type = handler.headers.get("Content-Type", "application/octet-stream")
		self.blobs[sha] = (content_type, data)
		extension = {"image/png": ".png", "image/jpeg": ".jpg", "video/mp4": ".mp4"}.get(content_type, "")
		return self.reply(handler, 201, {"url": f"{self.url}/{sha}{extension}", "sha256": sha, "size": len(data),
			"type": content_type, "uploaded": int(time.time())})
