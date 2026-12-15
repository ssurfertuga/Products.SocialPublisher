"""Fake Telegram Bot API on 127.0.0.1 (no network). Checks the token, the chat and the request formats."""

import json
import threading
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

TOKEN = "123456:TEST-token_abc"


class MockTelegram:
	"""mode: "ok" | "flood" | "not_admin" | "drop" (closes the connection after reading a post) | "fail_text"."""

	def __init__(self, mode="ok", chat="@annatest"):
		self.mode = mode
		self.chat = chat
		self.calls = []          # (method, fields, files {name: (filename, content type, bytes)})
		self.next_id = 100
		server = self

		class Handler(BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_POST(self):
				server.handle(self)

		self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
		threading.Thread(target=self.server.serve_forever, daemon=True).start()

	def close(self):
		self.server.shutdown()
		self.server.server_close()

	@property
	def posts(self):
		return [c for c in self.calls if c[0].startswith("send")]

	def reply(self, handler, status, body):
		raw = json.dumps(body).encode()
		handler.send_response(status)
		handler.send_header("Content-Type", "application/json")
		handler.send_header("Content-Length", str(len(raw)))
		handler.end_headers()
		handler.wfile.write(raw)

	def handle(self, handler):
		length = int(handler.headers.get("Content-Length") or 0)
		raw = handler.rfile.read(length)
		_, token, method = handler.path.split("/", 2)
		content_type = handler.headers.get("Content-Type", "")
		files = {}
		if content_type.startswith("multipart/form-data"):
			message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + raw)
			fields = {}
			for part in message.iter_parts():
				name = part.get_param("name", header="content-disposition")
				filename = part.get_filename()
				if filename is not None:
					files[name] = (filename, part.get_content_type(), part.get_payload(decode=True))
				else:
					value = part.get_payload(decode=True).decode()
					fields[name] = json.loads(value) if value[:1] in "[{" or value in ("true", "false") else value
		else:
			fields = json.loads(raw) if raw else {}
		self.calls.append((method, fields, files))
		if token != "bot" + TOKEN:
			return self.reply(handler, 401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
		if method == "getMe":
			return self.reply(handler, 200, {"ok": True, "result": {"id": 42, "is_bot": True, "username": "anna_test_bot"}})
		if fields.get("chat_id") != self.chat:
			return self.reply(handler, 400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})
		if method == "getChat":
			return self.reply(handler, 200, {"ok": True, "result": {"id": -1001234, "type": "channel", "title": "Test <b>channel</b>",
				"username": self.chat[1:]}})
		if method == "getChatMember":
			admin = self.mode != "not_admin"
			return self.reply(handler, 200, {"ok": True, "result": {"status": "administrator" if admin else "member",
				"can_post_messages": admin}})
		if self.mode == "flood":
			return self.reply(handler, 429, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 7",
				"parameters": {"retry_after": 7}})
		if self.mode == "drop":
			handler.close_connection = True
			handler.connection.close()
			return
		if method == "sendMessage" and self.mode == "fail_text":
			return self.reply(handler, 400, {"ok": False, "error_code": 400, "description": "Bad Request: text broken"})
		if method == "sendMessage" and not 1 <= len(fields.get("text", "")) <= 4096:
			return self.reply(handler, 400, {"ok": False, "error_code": 400, "description": "Bad Request: message is too long"})
		if len(fields.get("caption", "")) > 1024:
			return self.reply(handler, 400, {"ok": False, "error_code": 400, "description": "Bad Request: caption too long"})
		chat = {"id": -1001234, "type": "channel", "username": self.chat[1:]}
		if method == "sendMediaGroup":
			result = []
			for item in fields["media"]:
				assert item["media"].startswith("attach://") and item["media"][9:] in files
				self.next_id += 1
				result.append({"message_id": self.next_id, "chat": chat})
			return self.reply(handler, 200, {"ok": True, "result": result})
		self.next_id += 1
		return self.reply(handler, 200, {"ok": True, "result": {"message_id": self.next_id, "chat": chat}})
