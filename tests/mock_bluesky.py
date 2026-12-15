"""Fake Bluesky PDS (createSession, resolveHandle, uploadBlob, createRecord) and a web page for link cards."""

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlsplit

HANDLE = "annatest.bsky.social"
APP_PASSWORD = "abcd-efgh-ijkl-mnop"
DID = "did:plc:testanna123"
KNOWN = {"friend.bsky.social": "did:plc:friend456"}


class MockBluesky:
	"""mode: "ok" | "rate" (createRecord 429) | "drop" (closes the connection after createRecord)."""

	def __init__(self, mode="ok", page=None):
		self.mode = mode
		self.sessions = 0
		self.blobs = {}
		self.records = []
		self.resolved = []
		self.page = page          # HTML served at /page
		self.page_image = None    # (content type, bytes) at /og.png
		server = self

		class Handler(BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_GET(self):
				server.handle(self, "GET")

			def do_POST(self):
				server.handle(self, "POST")

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
		threading.Thread(target=self.server.serve_forever, daemon=True).start()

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

	def handle(self, handler, method):
		length = int(handler.headers.get("Content-Length") or 0)
		raw = handler.rfile.read(length)
		parts = urlsplit(handler.path)
		path = parts.path
		if path == "/page" and self.page is not None:
			return self.reply(handler, 200, self.page.encode("utf-8"), "text/html; charset=utf-8")
		if path == "/og.png" and self.page_image:
			return self.reply(handler, 200, self.page_image[1], self.page_image[0])
		if path == "/xrpc/com.atproto.server.createSession":
			body = json.loads(raw)
			if (body.get("identifier"), body.get("password")) != (HANDLE, APP_PASSWORD):
				return self.reply(handler, 401, {"error": "AuthenticationRequired", "message": "Invalid identifier or password"})
			self.sessions += 1
			return self.reply(handler, 200, {"did": DID, "handle": HANDLE, "accessJwt": f"jwt{self.sessions}",
				"refreshJwt": "refresh", "email": "user@example.org"})
		if path == "/xrpc/com.atproto.identity.resolveHandle":
			handle = parse_qs(parts.query)["handle"][0]
			self.resolved.append(handle)
			if handle in KNOWN:
				return self.reply(handler, 200, {"did": KNOWN[handle]})
			return self.reply(handler, 400, {"error": "InvalidRequest", "message": "Unable to resolve handle"})
		if handler.headers.get("Authorization") != f"Bearer jwt{self.sessions}":
			return self.reply(handler, 400, {"error": "ExpiredToken", "message": "Token has expired"})
		if path == "/xrpc/com.atproto.repo.uploadBlob":
			if len(raw) > 1000000:
				return self.reply(handler, 400, {"error": "BlobTooLarge", "message": "too large"})
			cid = "bafk" + hashlib.sha256(raw).hexdigest()[:20]
			self.blobs[cid] = (handler.headers.get("Content-Type"), raw)
			return self.reply(handler, 200, {"blob": {"$type": "blob", "ref": {"$link": cid},
				"mimeType": handler.headers.get("Content-Type"), "size": len(raw)}})
		if path == "/xrpc/com.atproto.repo.createRecord":
			if self.mode == "rate":
				return self.reply(handler, 429, {"error": "RateLimitExceeded", "message": "Rate Limit Exceeded"},
					headers=[("ratelimit-reset", "9999999999")])
			if self.mode == "drop":
				handler.close_connection = True
				handler.connection.close()
				return
			body = json.loads(raw)
			assert body["repo"] == DID and body["collection"] == "app.bsky.feed.post"
			record = body["record"]
			if len(record["text"]) > 3000:
				return self.reply(handler, 400, {"error": "InvalidRecord", "message": "text too long"})
			for image in (record.get("embed") or {}).get("images", []):
				assert image["image"]["ref"]["$link"] in self.blobs
			self.records.append(record)
			rkey = f"3lrec{len(self.records)}"
			return self.reply(handler, 200, {"uri": f"at://{DID}/app.bsky.feed.post/{rkey}", "cid": "bafyrec"})
		return self.reply(handler, 404, {"error": "MethodNotImplemented", "message": "not here"})
