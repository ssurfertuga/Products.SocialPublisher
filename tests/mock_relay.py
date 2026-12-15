"""A fake Nostr relay on 127.0.0.1 for tests. Never connects anywhere."""

import json
import threading

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve


class MockRelay:
	"""mode: "ok" | "duplicate" | "blocked" | "ratelimited" | "silent".
	stored: events returned for REQ (relay lists). received: events received with EVENT."""

	def __init__(self, mode="ok", stored=()):
		self.mode = mode
		self.stored = list(stored)
		self.received = []
		self.server = serve(self._handler, "127.0.0.1", 0)
		self.port = self.server.socket.getsockname()[1]
		self.url = f"ws://127.0.0.1:{self.port}"
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
		self.thread.start()

	def close(self):
		self.server.shutdown()
		self.thread.join(5)

	def _handler(self, ws):
		try:
			self._serve(ws)
		except ConnectionClosed:
			pass

	def _serve(self, ws):
		for raw in ws:
			message = json.loads(raw)
			if message[0] == "EVENT":
				event = message[1]
				self.received.append(event)
				if self.mode == "silent":
					continue
				reply = {
					"ok": ["OK", event["id"], True, ""],
					"duplicate": ["OK", event["id"], False, "duplicate: already have this event"],
					"blocked": ["OK", event["id"], False, "blocked: <script>not welcome</script>"],
					"ratelimited": ["OK", event["id"], False, "rate-limited: slow down"],
				}[self.mode]
				ws.send(json.dumps(["NOTICE", "hello from the mock relay"]))
				ws.send(json.dumps(reply))
			elif message[0] == "REQ":
				sub = message[1]
				for event in self.stored:
					ws.send(json.dumps(["EVENT", sub, event]))
				ws.send(json.dumps(["EOSE", sub]))
			elif message[0] == "CLOSE":
				pass
