"""A fake X API on 127.0.0.1 for tests: OAuth 2.0 with PKCE like X documents it (confidential client, codes
single-use, refresh tokens replaced on every refresh). Never connects anywhere."""

import base64
import hashlib
import json
from email.parser import BytesParser
from email.policy import HTTP
import secrets
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlsplit

CLIENT = {
	"client_id": "test-client-id",
	"client_secret": "test-client-secret-0123456789",
}


class MockX:
	"""mode: "ok" | "unauthorized" | "no_credits" | "duplicate" | "rate_limited" | "server_error"
	| "drop" (closes the connection after reading a post) | "no_id"."""

	def __init__(self, mode="ok", username="testaccount", expires_in=7200, scope=None):
		self.mode = mode
		self.username = username
		self.subscription = "None"  # subscription_type of the user: "None", "Basic", "Premium", "PremiumPlus"
		self.user_lookups = 0
		self.expires_in = expires_in
		self.scope = scope or "tweet.read tweet.write users.read offline.access media"
		self.requests = []
		self.codes = {}
		self.access = set()
		self.refresh = set()
		self.revoked = []
		self.media = {}            # media id -> {"category", "data", "type", "state", "polls", "alt"}
		self.balance = 25.0        # GET /2/usage/credits total; None = 404 (as some forum posts report)
		self.balance_calls = 0
		self.processing_polls = 0  # STATUS answers "in_progress" this many times before "succeeded"
		self.next_media = 1700000000000000000
		self.lock = threading.Lock()
		mock = self

		class Handler(BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_GET(self):
				mock._handle(self, "GET")

			def do_POST(self):
				mock._handle(self, "POST")

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
		self.authorize_url = self.url + "/i/oauth2/authorize"
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
		self.thread.start()

	def close(self):
		self.server.shutdown()
		self.server.server_close()

	@property
	def posts(self):
		return [r for r in self.requests if r["path"] == "/2/tweets"]

	def authorize(self, url):
		"""What X's authorization page does when the owner clicks "Authorize": returns the callback address."""
		query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
		assert query["response_type"] == "code"
		assert query["client_id"] == CLIENT["client_id"]
		assert query["code_challenge_method"] == "S256"
		assert set(query["scope"].split()) >= {"tweet.write", "offline.access"}
		code = secrets.token_urlsafe(16)
		self.codes[code] = (query["code_challenge"], query["redirect_uri"])
		return f"{query['redirect_uri']}?state={query['state']}&code={code}"

	def _issue(self):
		access = secrets.token_urlsafe(16)
		refresh = secrets.token_urlsafe(16)
		self.access.add(access)
		self.refresh.add(refresh)
		return {
			"token_type": "bearer",
			"expires_in": self.expires_in,
			"access_token": access,
			"scope": self.scope,
			"refresh_token": refresh,
		}

	def _reply(self, handler, status, body, headers=()):
		raw = json.dumps(body).encode()
		handler.send_response(status)
		handler.send_header("Content-Type", "application/json")
		handler.send_header("Content-Length", str(len(raw)))
		for name, value in headers:
			handler.send_header(name, value)
		handler.end_headers()
		handler.wfile.write(raw)

	def _client_ok(self, handler):
		pair = f"{CLIENT['client_id']}:{CLIENT['client_secret']}".encode()
		return handler.headers.get("Authorization", "") == "Basic " + base64.b64encode(pair).decode()

	def _token(self, handler, form):
		if not self._client_ok(handler):
			return self._reply(handler, 401, {"error": "unauthorized_client", "error_description": "<b>bad client</b>"})
		with self.lock:
			if form.get("grant_type") == "authorization_code":
				found = self.codes.pop(form.get("code", ""), None)
				if found is None:
					return self._reply(handler, 400, {"error": "invalid_request",
						"error_description": "Value passed for the authorization code was invalid."})
				challenge, redirect_uri = found
				verifier = form.get("code_verifier", "")
				computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
				if computed != challenge or form.get("redirect_uri") != redirect_uri:
					return self._reply(handler, 400, {"error": "invalid_request",
						"error_description": "PKCE or redirect_uri mismatch"})
				return self._reply(handler, 200, self._issue())
			if form.get("grant_type") == "refresh_token":
				token = form.get("refresh_token", "")
				if token not in self.refresh:
					return self._reply(handler, 400, {"error": "invalid_request",
						"error_description": "Value passed for the token was invalid."})
				self.refresh.discard(token)
				return self._reply(handler, 200, self._issue())
		return self._reply(handler, 400, {"error": "unsupported_grant_type"})

	def _multipart(self, handler, raw):
		message = BytesParser(policy=HTTP).parsebytes(
			b"Content-Type: " + handler.headers["Content-Type"].encode() + b"\r\n\r\n" + raw)
		fields = {}
		for part in message.iter_parts():
			name = part.get_param("name", header="content-disposition")
			fields[name] = part.get_payload(decode=True)
		return fields

	def _new_media(self, category, mime, data=b""):
		self.next_media += 1
		media_id = str(self.next_media)
		self.media[media_id] = {"category": category, "data": data, "type": mime, "state": "", "polls": 0, "alt": ""}
		return media_id

	def _media(self, handler, method, path, query, body):
		if path == "/2/media/upload" and method == "POST":
			media_id = self._new_media(body["media_category"].decode(), "", body["media"])
			return self._reply(handler, 200, {"data": {"id": media_id, "media_key": f"3_{media_id}"}})
		if path == "/2/media/upload/initialize":
			media_id = self._new_media(body["media_category"], body["media_type"])
			self.media[media_id]["total"] = body["total_bytes"]
			return self._reply(handler, 200, {"data": {"id": media_id, "expires_after_secs": 86400}})
		if path.endswith("/append"):
			media_id = path.split("/")[-2]
			self.media[media_id]["data"] += body["media"]
			self.media[media_id].setdefault("segments", []).append(int(body["segment_index"]))
			return self._reply(handler, 200, {})
		if path.endswith("/finalize"):
			media_id = path.split("/")[-2]
			item = self.media[media_id]
			if len(item["data"]) != item.get("total"):
				return self._reply(handler, 400, {"detail": "size mismatch"})
			item["state"] = "pending" if item["category"] == "tweet_video" else "succeeded"
			info = {"state": item["state"], "check_after_secs": 1} if item["state"] == "pending" else None
			data = {"id": media_id, "size": len(item["data"])}
			if info:
				data["processing_info"] = info
			return self._reply(handler, 200, {"data": data})
		if path == "/2/media/upload" and method == "GET":
			item = self.media[query["media_id"][0]]
			item["polls"] += 1
			state = "in_progress" if item["polls"] <= self.processing_polls else "succeeded"
			item["state"] = state
			return self._reply(handler, 200, {"data": {"id": query["media_id"][0],
				"processing_info": {"state": state, "check_after_secs": 1}}})
		if path == "/2/media/metadata":
			self.media[body["id"]]["alt"] = body["metadata"]["alt_text"]["text"]
			return self._reply(handler, 200, {"data": {"id": body["id"]}})
		return self._reply(handler, 404, {"title": "Not Found"})

	def _handle(self, handler, method):
		length = int(handler.headers.get("Content-Length") or 0)
		raw = handler.rfile.read(length) if length else b""
		path = urlsplit(handler.path).path
		query = parse_qs(urlsplit(handler.path).query)
		content_type = handler.headers.get("Content-Type", "")
		if content_type.startswith("application/x-www-form-urlencoded"):
			body = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
		elif content_type.startswith("multipart/form-data"):
			body = self._multipart(handler, raw)
		else:
			body = json.loads(raw) if raw else None
		self.requests.append({"method": method, "path": path, "body": body})
		if path == "/2/oauth2/token" and method == "POST":
			return self._token(handler, body)
		if path == "/2/oauth2/revoke" and method == "POST":
			if not self._client_ok(handler):
				return self._reply(handler, 401, {"error": "unauthorized_client"})
			self.revoked.append(body.get("token"))
			self.access.discard(body.get("token"))
			self.refresh.discard(body.get("token"))
			return self._reply(handler, 200, {"revoked": True})
		if self.mode == "drop" and path == "/2/tweets":
			handler.close_connection = True
			handler.connection.close()
			return
		bearer = handler.headers.get("Authorization", "")
		if not bearer.startswith("Bearer ") or bearer[7:] not in self.access or self.mode == "unauthorized":
			return self._reply(handler, 401, {"title": "Unauthorized", "detail": "Unauthorized <b>bad</b>"})
		if method == "GET" and path == "/2/usage/credits":
			self.balance_calls += 1
			if self.balance is None:
				return self._reply(handler, 404, {"title": "Not Found Error", "detail": "Could not find <b>it</b>"})
			return self._reply(handler, 200, {"data": {"total_balance": max(0.0, self.balance),
				"prepaid_balance": self.balance - 0.5, "free_balance": 0.5,
				"free_grants": [{"amount": 0.5, "expires_at": "2027-01-31T00:00:00Z"}]}})
		if path.startswith("/2/media/"):
			if "media" not in self.scope.split():
				return self._reply(handler, 403, {"title": "Forbidden", "detail": "missing scope media"})
			return self._media(handler, method, path, query, body)
		if method == "GET" and path == "/2/users/me":
			self.user_lookups += 1
			user = {"id": "1", "username": self.username}
			if "subscription_type" in ",".join(query.get("user.fields", [])):
				user["subscription_type"] = self.subscription
			return self._reply(handler, 200, {"data": user})
		if method == "POST" and path == "/2/tweets":
			if len(body.get("text", "")) > (280 if self.subscription == "None" else 25000):
				return self._reply(handler, 400, {"title": "Invalid Request", "detail": "Text too long."})
			if self.mode == "no_credits":
				return self._reply(handler, 402, {"title": "Payment Required", "detail": "No credits left"})
			if self.mode == "duplicate":
				return self._reply(handler, 403, {"detail": "You are not allowed to create a Tweet with duplicate content."})
			if self.mode == "rate_limited":
				return self._reply(handler, 429, {"title": "Too Many Requests"}, [("x-rate-limit-reset", "1800000000")])
			if self.mode == "server_error":
				return self._reply(handler, 503, {"title": "Service Unavailable"})
			if self.mode == "no_id":
				return self._reply(handler, 201, {"data": {}})
			for media_id in (body.get("media") or {}).get("media_ids", []):
				if media_id not in self.media or self.media[media_id]["state"] not in ("", "succeeded"):
					return self._reply(handler, 400, {"detail": f"media {media_id} not ready"})
			return self._reply(handler, 201, {"data": {"id": "1800000000000000001", "text": body["text"]}})
		return self._reply(handler, 404, {"title": "Not Found"})
