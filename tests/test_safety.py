"""What must hold when things go wrong: double clicks, write conflicts, copies of the object, hostile addresses."""

import io
import socket
import threading
import time
import unittest
from unittest import mock

import transaction
from AccessControl.Permissions import view_management_screens
from Testing import ZopeTestCase
from ZODB.DB import DB
from ZODB.DemoStorage import DemoStorage
from ZODB.POSException import ConflictError

from Products.SocialPublisher import permissions
from Products.SocialPublisher import registry
from Products.SocialPublisher.lib import media
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.telegram import Telegram
from Products.SocialPublisher.publisher import STALE_PREPARING
from Products.SocialPublisher.publisher import STALE_SENDING
from Products.SocialPublisher.publisher import SocialPublisher

ZopeTestCase.installProduct("SocialPublisher")


def setUpModule():
	from Testing.ZopeTestCase import layer
	layer.ZopeLite.setUp()
	from Zope2.App import zcml
	zcml.load_site()                        # object events, as in a running Zope


class Fake(Platform):
	"""A platform that counts what it sends; slow to prepare, as uploads are."""

	id = "fake"
	title = "Fake"
	uses_authorization = True
	fields = (Field("key", "Key", secret=True),)
	sent = []
	refreshed = []
	pause = 0
	on_prepare = on_send = None

	def check(self, text, link=None):
		return {"ok": True, "length": len(text), "max_length": None, "warnings": []}

	def prepare(self, text, link=None, media=None):
		time.sleep(self.pause)
		if Fake.on_prepare:
			Fake.on_prepare()
		return {"text": text}

	def estimate_cost(self, payload):
		return 0.5

	def send(self, payload):
		Fake.sent.append(payload["text"])
		if Fake.on_send:
			Fake.on_send()
		return {"remote_id": str(len(Fake.sent)), "url": "", "details": {}}

	def needs_refresh(self):
		return bool(self.tokens) and self.tokens["n"] == 0

	def refresh_tokens(self):
		time.sleep(0.2)
		Fake.refreshed.append(1)
		return {"n": self.tokens["n"] + 1}


class FakePlatform:
	def setUp(self):
		found, errors = registry.platforms()
		self.cache = registry._cache
		registry._cache = (dict(found, fake=Fake), errors)
		Fake.sent, Fake.refreshed, Fake.pause = [], [], 0
		Fake.on_prepare = Fake.on_send = None
		super().setUp()

	def tearDown(self):
		super().tearDown()
		registry._cache = self.cache

	def fill(self, sp):
		sp.dry_run = False
		sp._set_account("one", {"platform": "fake", "title": "One", "enabled": True, "default": True, "settings": {}})
		sp._set_secrets("one", {"key": "secret"})


class Conflicts(FakePlatform, unittest.TestCase):
	"""Several threads on one database, as Zope's threads are."""

	def setUp(self):
		super().setUp()
		self.db = DB(DemoStorage())         # merges changes of different entries, as a real database does
		with self.db.transaction() as conn:
			conn.root()["sp"] = SocialPublisher("sp")
			self.fill(conn.root()["sp"])

	def tearDown(self):
		transaction.abort()
		self.db.close()
		super().tearDown()

	def request(self, action):
		"""Run action(publisher) as Zope does: again after a write conflict."""
		for _attempt in range(4):
			transaction.begin()
			conn = self.db.open()
			try:
				result = action(conn.root()["sp"])
				transaction.commit()
				return result
			except ConflictError:
				transaction.abort()
			finally:
				transaction.abort()
				conn.close()
		raise AssertionError("too many conflicts")

	def together(self, action, count=2):
		results = []
		barrier = threading.Barrier(count)

		def first(sp):
			try:
				barrier.wait(2)
			except threading.BrokenBarrierError:
				pass
			return action(sp)
		threads = [threading.Thread(target=lambda: results.append(self.request(first))) for _ in range(count)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		return results

	def entry(self, number=0):
		return self.request(lambda sp: sp.history()[number])

	def test_double_click_posts_once(self):
		def fill(sp):
			for number in range(5):
				sp._save(dict(sp._new_entry(f"old {number}", "", ["one"]), id=number))
		self.request(fill)          # with entries in the log, two new ones are no conflict by themselves
		Fake.pause = 0.3
		results = self.together(lambda sp: sp.post("twice?"), 3)
		self.assertEqual(Fake.sent, ["twice?"])
		self.assertEqual(len({r["id"] for r in results}), 1)
		self.assertEqual(self.entry()["status"], "done")

	def test_double_queue_is_one_entry(self):
		later = time.time() + 3600
		self.assertEqual(len(set(self.together(lambda sp: sp.queue("later", when=later)))), 1)
		self.assertEqual(self.request(lambda sp: len(sp.history())), 1)

	def test_queue_run_twice_sends_once(self):
		self.request(lambda sp: sp.queue("due", when=time.time() + 0.1))
		time.sleep(0.2)
		Fake.pause = 0.2
		self.together(lambda sp: sp.process_queue())
		self.assertEqual(Fake.sent, ["due"])

	def conflict(self, times):
		"""A write conflict at the next commits."""
		real = transaction.manager.commit
		left = [times]

		def commit():
			if left[0]:
				left[0] -= 1
				raise ConflictError("test")
			return real()
		return mock.patch.object(type(transaction.manager), "commit", lambda manager: commit())

	def test_conflict_before_sending(self):
		patches = []

		def start():
			Fake.on_prepare = None
			patches.append(self.conflict(2))
			patches[0].start()
		Fake.on_prepare = start
		try:
			self.assertEqual(self.request(lambda sp: sp.post("once"))["status"], "done")
		finally:
			patches[0].stop()
		self.assertEqual(Fake.sent, ["once"])

	def test_conflict_after_sending_keeps_result_and_cost(self):
		patches = []

		def start():
			patches.append(self.conflict(3))
			patches[0].start()
		Fake.on_send = start
		try:
			self.request(lambda sp: sp.post("paid"))
		finally:
			patches[0].stop()
		self.assertEqual(Fake.sent, ["paid"])
		self.assertEqual(self.entry()["status"], "done")
		self.assertEqual([row["cost"] for row in self.request(lambda sp: sp.spending())], [0.5])

	def test_error_after_posting_keeps_result(self):
		def action(sp):
			sp.post("then an error")
			raise RuntimeError("the page broke")
		with self.assertRaises(RuntimeError):
			self.request(action)
		self.assertEqual(self.entry()["status"], "done")

	def test_unexpected_error_while_preparing(self):
		def broken():
			raise KeyError("bug")
		Fake.on_prepare = broken
		with self.assertLogs("Products.SocialPublisher", "ERROR"):
			self.request(lambda sp: sp.post("never sent"))
		self.assertEqual((self.entry()["status"], Fake.sent), ("failed", []))

	def test_interrupted(self):
		"""The server stopped while preparing (nothing posted) or while sending (perhaps posted, perhaps charged)."""
		def stop(sp, payload, age):
			entry = sp._new_entry("stopped" + str(age), "", ["one"])
			entry["results"]["one"].update(status="sending", sending_ts=time.time() - age, cost=0.5, **payload)
			sp._save(entry)
		self.request(lambda sp: stop(sp, {}, STALE_SENDING + 10))
		self.request(lambda sp: sp.process_queue())
		self.assertEqual(self.entry()["results"]["one"]["status"], "sending")
		self.request(lambda sp: stop(sp, {}, STALE_PREPARING + 10))
		self.request(lambda sp: stop(sp, {"payload": {"text": "x"}}, STALE_SENDING + 10))
		self.request(lambda sp: sp.process_queue())
		self.assertEqual([self.entry(n)["results"]["one"]["status"] for n in (0, 1)], ["unknown", "failed"])
		self.assertEqual(self.request(lambda sp: len(sp.spending())), 1)
		self.assertEqual(Fake.sent, [])

	def test_one_refresh_of_a_single_use_token(self):
		def connect(sp):
			sp._tokens["one"] = {"n": 0}
		self.request(connect)
		self.together(lambda sp: sp._fresh_tokens("one", sp._make_platform("one")), 3)
		self.assertEqual(Fake.refreshed, [1])


class InZope(FakePlatform, ZopeTestCase.FunctionalTestCase):
	def afterSetUp(self):
		self.setRoles(["Manager"])
		self.folder.manage_addProduct["OFSP"].manage_addFolder("site")
		self.folder.manage_addProduct["OFSP"].manage_addFolder("other")
		self.folder.site.manage_addProduct["SocialPublisher"].manage_addSocialPublisher("sp", "Test")
		self.sp = self.folder.site.sp
		self.fill(self.sp)
		self.sp._tokens["one"] = {"n": 1}
		self.auth = f"{ZopeTestCase.user_name}:{ZopeTestCase.user_password}"

	def get(self, page, query):
		return self.publish(f"/{self.sp.absolute_url(1)}/{page}?{query}", basic=self.auth).getBody().decode()

	def assert_clean(self, copied):
		self.assertEqual((copied._secrets, len(copied._tokens), copied.dry_run), ({}, 0, True))
		self.assertNotEqual(copied._csrf_key, self.sp._csrf_key)
		self.assertEqual([e["status"] for e in copied.history()], ["cancelled"])
		self.assertEqual(copied._accounts["one"]["title"], "One")

	def test_copies_have_no_keys(self):
		self.sp.queue("waiting", when=time.time() + 3600)
		self.folder.other.manage_pasteObjects(self.folder.site.manage_copyObjects(["sp"]))
		self.assert_clean(self.folder.other.sp)
		self.folder.other.manage_pasteObjects(self.folder.manage_copyObjects(["site"]))
		self.assert_clean(self.folder.other.site.sp)
		self.assertEqual((self.sp._secrets["one"], self.sp.dry_run), ({"key": "secret"}, False))
		self.assertEqual(self.sp.history()[0]["status"], "queued")

	def test_moving_needs_the_right_to_the_accounts(self):
		self.sp.manage_permission(permissions.MANAGE_ACCOUNTS, [], 0)
		self.assertFalse(self.sp.cb_isMoveable())
		self.sp.manage_permission(permissions.MANAGE_ACCOUNTS, ["Manager"], 0)
		transaction.savepoint(optimistic=True)
		self.assertTrue(self.sp.cb_isMoveable())
		self.folder.other.manage_pasteObjects(self.folder.site.manage_cutObjects(["sp"]))
		self.assertEqual(self.folder.other.sp._secrets["one"], {"key": "secret"})

	def test_addresses_fill_in_nothing(self):
		evil = "keep.text:record=EVILTEXT&keep.accounts:record:list=one&message=EVILTEXT&error=EVILTEXT"
		page = self.get("manage_compose", evil)
		self.assertIn("Compose", page)
		self.assertNotIn("EVILTEXT", page)
		self.assertNotIn("EVILTEXT", self.get("manage_main", evil))
		self.assertNotIn("EVILTEXT", self.get("manage_accounts", "message=EVILTEXT&error=EVILTEXT"
			"&proposal.pr_account:record=one&proposal.pr_message:record=EVILTEXT"))
		self.assertNotIn("EVILTEXT", self.get("manage_log", "message=EVILTEXT&error=EVILTEXT"))

	def test_log_stays_hidden(self):
		self.sp.post("SECRETPOST", force=True)
		entry = self.sp.history()[0]["id"]
		self.sp.manage_permission(permissions.VIEW_LOG, [], 0)
		self.sp.manage_permission(permissions.POST, ["Manager"], 0)
		self.sp.manage_permission(view_management_screens, ["Manager"], 0)
		body = f"_authenticator={self.sp._csrf_token()}&do=cancel&entry_id={entry}".encode()
		page = self.publish(f"/{self.sp.absolute_url(1)}/manage_logAction", basic=self.auth, request_method="POST",
			stdin=io.BytesIO(body), env={"CONTENT_TYPE": "application/x-www-form-urlencoded",
				"CONTENT_LENGTH": str(len(body))}).getBody().decode()
		self.assertIn(str(entry), page)
		self.assertNotIn("SECRETPOST", page)


class Addresses(unittest.TestCase):
	def test_public(self):
		for address in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946", "64:ff9b::5db8:d822", "::ffff:93.184.216.34"):
			self.assertTrue(media.is_public(address), address)
		for address in ("127.0.0.1", "0.0.0.0", "169.254.169.254", "224.0.0.1", "::1", "::", "fe80::1%eth0", "fc00::1",
				"ff0e::1", "fec0::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::", "::127.0.0.1"):
			self.assertFalse(media.is_public(address), address)

	def test_bad_addresses(self):
		for url in ("https://example.org:99999/", "https://[::1", "https://" + "a" * 70 + ".example/"):
			with self.assertRaises(media.MediaError):
				media.check_public_url(url)

	def test_connects_to_the_checked_address(self):
		"""A DNS server that answers with a private address the second time gets nowhere."""
		answers = [[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]]
		tried = []

		def connect(address, *args, **kwargs):
			tried.append(address)
			raise OSError("stop here")
		with mock.patch.object(media.socket, "getaddrinfo", lambda *a, **k: answers.pop(0)), \
				mock.patch.object(media.socket, "create_connection", connect):
			with self.assertRaises(media.MediaError):
				media.download("https://rebind.example/a.png", 1000)
		self.assertEqual(tried, [("93.184.216.34", 443)])

	def answer(self, body, pause=0):
		"""Download from a local server that sends body piece by piece."""
		server = socket.create_server(("127.0.0.1", 0))

		def serve():
			client, _ = server.accept()
			with client:
				client.recv(4096)
				try:
					for piece in body:
						client.sendall(piece)
						time.sleep(pause)
				except OSError:
					pass
		thread = threading.Thread(target=serve)
		thread.start()
		try:
			with mock.patch.object(media, "ALLOW_PRIVATE", True):
				return media.download(f"http://127.0.0.1:{server.getsockname()[1]}/a.png", 1000, timeout=2)
		finally:
			server.close()
			thread.join()

	def test_incomplete_and_slow(self):
		head = b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 10\r\n\r\n"
		self.assertEqual(self.answer([head, b"12345", b"67890"])[1], 10)
		with self.assertRaisesRegex(media.MediaError, "incomplete"):
			self.answer([head, b"12345"])
		with mock.patch.object(media, "MAX_SECONDS", 0.3), self.assertRaisesRegex(media.MediaError, "slowly"):
			self.answer([head] + [b"1"] * 10, pause=0.1)

	def test_bot_token_never_in_an_error(self):
		for token in ("123:abc def", "123:abc\n", "123:a/../b", "123:a?b", "x:abc", "123:"):
			with self.assertRaises(ConfigError) as caught:
				Telegram({"chat_id": "@channel"}, {"bot_token": token}).test_connection()
			self.assertNotIn("abc", str(caught.exception))


if __name__ == "__main__":
	unittest.main()
