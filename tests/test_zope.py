"""The Social Publisher inside Zope: ZMI forms, permissions, CSRF, the API, transactions, and the
hostile-value test of every ZMI page (decision 8). Uses local mock relays / mock X only."""

import copy
import hashlib
import io
import json
import time
import unittest
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit

import transaction
from Testing import ZopeTestCase

from mock_relay import MockRelay
from mock_x import CLIENT as X_CLIENT
from mock_x import MockX
from Products.SocialPublisher.lib import bech32
from Products.SocialPublisher.publisher import SocialPublisher

ZopeTestCase.installProduct("SocialPublisher")
ZopeTestCase.installProduct("PythonScripts")

TEST_NSEC = bech32.encode("nsec", bytes.fromhex("B7E151628AED2A6ABF7158809CF4F3C762E7160F38B4DA56A784D9045190CFEF"))
AUTH = f"{ZopeTestCase.user_name}:{ZopeTestCase.user_password}"

HOSTILE = (
	"<script>alert(1)</script>",
	'"><img src=x onerror=alert(1)>',
	"</textarea><b>broken</b>",
	"</pre><i>broken</i>",
	"' onmouseover='alert(1)",
)


def setUpModule():
	"""plain unittest has no layers: set up the ZopeLite layer that zope.testrunner would."""
	from Testing.ZopeTestCase import layer
	layer.ZopeLite.setUp()


class ZopeTests(ZopeTestCase.FunctionalTestCase):
	def afterSetUp(self):
		self.setRoles(["Manager"])
		self.folder.manage_addProduct["SocialPublisher"].manage_addSocialPublisher("social_publisher", "Test")
		self.sp = self.folder.social_publisher
		self.base = "/" + self.sp.absolute_url(1)
		self.mocks = []

	def beforeTearDown(self):
		for mock in self.mocks:
			mock.close()

	def relay(self, mode="ok"):
		relay = MockRelay(mode)
		self.mocks.append(relay)
		return relay

	# Helpers

	def token(self):
		return self.sp._csrf_token()

	def post_form(self, method, fields, token=True):
		data = list(fields.items()) if isinstance(fields, dict) else list(fields)
		if token:
			data.append(("_authenticator", self.token()))
		body = urlencode(data, doseq=True).encode()
		return self.publish(
			f"{self.base}/{method}", basic=AUTH, request_method="POST", stdin=io.BytesIO(body),
			env={"CONTENT_TYPE": "application/x-www-form-urlencoded", "CONTENT_LENGTH": str(len(body))},
		)

	def get(self, method, basic=AUTH):
		return self.publish(f"{self.base}/{method}", basic=basic)

	def add_nostr(self, account_id, relays, title="Nostr test", min_ok=1):
		self.post_form("manage_addAccount", {"platform": "nostr", "account_id": account_id, "account_title": title})
		self.post_form("manage_editAccount", {
			"account_id": account_id, "account_title": title, "account_enabled": "1", "account_default": "1",
			"f_nsec": TEST_NSEC, "f_relays": "\n".join(relays), "f_min_ok": str(min_ok),
			"f_index_relays": "\n".join(relays), "f_viewer_url": "https://njump.me/",
		})

	def assert_clean(self, body):
		for value in HOSTILE:
			self.assertNotIn(value, body, f"unescaped hostile value in page: {value}")
		self.assertNotIn('href="javascript:', body.lower())
		self.assertNotIn(TEST_NSEC, body)
		for secret in (X_CLIENT["client_secret"],):
			self.assertNotIn(secret, body)

	# Tests

	def test_tabs_and_dry_run(self):
		self.add_nostr("main_nostr", ["wss://relay.example"])
		for tab in ("manage_main", "manage_compose", "manage_accounts", "manage_log"):
			response = self.get(tab)
			self.assertEqual(response.getStatus(), 200, tab)
		body = self.get("manage_compose").getBody().decode()
		self.assertIn("Dry run:", body)
		self.assertIn("npub1", self.get("manage_accounts").getBody().decode())
		response = self.post_form("manage_composeAction", {"text": "Hello", "accounts:list": "main_nostr", "do": "post"})
		self.assertIn("dry-run", response.getBody().decode())
		self.assertEqual(self.sp.history(1)[0]["status"], "dry-run")

	def test_csrf_and_post_only(self):
		response = self.post_form("manage_addAccount", {"platform": "nostr", "account_id": "a"}, token=False)
		self.assertIn(response.getStatus(), (403, 404))
		self.assertNotIn("a", self.sp._accounts)
		response = self.publish(f"{self.base}/manage_addAccount?platform=nostr&account_id=b", basic=AUTH)
		self.assertIn(response.getStatus(), (403, 404, 405))
		self.assertNotIn("b", self.sp._accounts)

	def test_anonymous_and_url_api(self):
		self.assertEqual(self.get("manage_compose", basic=None).getStatus(), 401)
		for method in ("post?text=x", "accounts", "history", "isDryRun", "_secrets", "process_queue"):
			with self.subTest(method=method):
				self.assertIn(self.get(method).getStatus(), (403, 404))

	def test_secret_write_only(self):
		self.add_nostr("main_nostr", ["wss://relay.example"])
		self.assertEqual(self.sp._secrets["main_nostr"]["nsec"], TEST_NSEC)
		self.post_form("manage_editAccount", {
			"account_id": "main_nostr", "account_title": "T", "account_enabled": "1",
			"f_nsec": "", "f_relays": "wss://relay.example", "f_min_ok": "1",
		})
		self.assertEqual(self.sp._secrets["main_nostr"]["nsec"], TEST_NSEC)
		self.post_form("manage_editAccount", {
			"account_id": "main_nostr", "account_title": "T", "account_enabled": "1",
			"clear_nsec": "1", "f_relays": "wss://relay.example", "f_min_ok": "1",
		})
		self.assertNotIn("nsec", self.sp._secrets["main_nostr"])

	def test_post_api_duplicate_and_log(self):
		relay = self.relay()
		self.add_nostr("main_nostr", [relay.url])
		self.sp.manage_changeProperties(dry_run=False)
		first = self.sp.post("Hello for real", "https://example.org/")
		self.assertEqual(first["status"], "done")
		self.assertTrue(first["results"]["main_nostr"]["url"].startswith("https://njump.me/nevent1"))
		second = self.sp.post("Hello for real", "https://example.org/")
		self.assertEqual(second["id"], first["id"])
		self.assertEqual(len(relay.received), 1)
		forced = self.sp.post("Hello for real", "https://example.org/", force=True)
		self.assertNotEqual(forced["id"], first["id"])
		self.assertEqual(len(relay.received), 2)
		self.assertEqual(self.sp.post("Test only", dry_run=True)["status"], "dry-run")
		self.assertIn("&quot;content&quot;: &quot;Test only&quot;", self.get("manage_log").getBody().decode())
		self.assertEqual(len(relay.received), 2)
		log = self.get("manage_log").getBody().decode()
		self.assertIn("Hello for real", log)
		self.assertIn("1 of 1 relays accepted, 1 needed", log)
		self.assertIn('<span class="sr-only">accepted:</span>', log)
		self.assertNotIn("{&#x27;", log)
		self.assertNotIn("{'", log)

	def test_restricted_script(self):
		relay = self.relay()
		self.add_nostr("main_nostr", [relay.url])
		self.sp.manage_changeProperties(dry_run=False)
		self.folder.manage_addProduct["PythonScripts"].manage_addPythonScript("announce")
		self.folder.announce.ZPythonScript_edit(
			"text",
			"entry = context.social_publisher.post(text=text, accounts=['platform:nostr'])\n"
			"return entry['status'], [a['id'] for a in context.social_publisher.accounts()]\n",
		)
		self.assertEqual(self.folder.announce("From a script"), ("done", ["main_nostr"]))
		self.folder.manage_addProduct["PythonScripts"].manage_addPythonScript("snoop")
		self.folder.snoop.ZPythonScript_edit("", "return context.social_publisher._secrets\n")
		with self.assertRaises(Exception):
			self.folder.snoop()

	def test_queue_sends_after_commit_only(self):
		relay = self.relay()
		self.add_nostr("main_nostr", [relay.url])
		self.sp.manage_changeProperties(dry_run=False)
		transaction.commit()
		entry_id = self.sp.queue("Queued then aborted")
		transaction.abort()
		self.assertEqual(relay.received, [])
		self.assertNotIn(entry_id, self.sp._entries)
		entry_id = self.sp.queue("Queued and committed")
		transaction.commit()
		deadline = time.time() + 10
		while not relay.received and time.time() < deadline:
			time.sleep(0.1)
		self.assertEqual(len(relay.received), 1)
		self.sp._p_jar.sync()
		self.assertEqual(self.sp._entries[entry_id]["status"], "done")

	def add_x(self, mock, budget="1", account_id="main_x"):
		"""Add an X account through the Accounts tab and connect it: Connect, X's page, the callback."""
		self.post_form("manage_addAccount", {"platform": "x", "account_id": account_id, "account_title": "X"})
		self.post_form("manage_editAccount", {
			"account_id": account_id, "account_title": "X", "account_enabled": "1", "account_default": "1",
			"f_client_id": X_CLIENT["client_id"], "f_client_secret": X_CLIENT["client_secret"],
			"f_api_base": mock.url, "f_authorize_url": mock.authorize_url,
			"f_price_post_usd": "0.015", "f_price_link_usd": "0.2", "f_monthly_budget_usd": budget,
		})
		response = self.post_form("manage_connectAccount", {"account_id": account_id})
		self.assertEqual(response.getStatus(), 302)
		back = mock.authorize(response.getHeader("Location"))
		return self.callback(back)

	def callback(self, address, basic=AUTH):
		"""The browser coming back from X; on success follow the redirect into the ZMI frameset's right frame."""
		parts = urlsplit(address)
		self.assertTrue(parts.path.endswith("/social_publisher/oauth_callback"))
		response = self.publish(f"{self.base}/oauth_callback?{parts.query}", basic=basic)
		if response.getStatus() != 302:
			return response
		location = urlsplit(response.getHeader("Location"))
		if location.path == "/manage":
			location = urlsplit(parse_qs(location.query)["came_from"][0])
		self.assertEqual(location.path, f"{self.base}/manage_accounts")
		return self.publish(f"{location.path}?{location.query}", basic=basic)

	def test_callback_into_root_frameset(self):
		"""A user who may use the root ZMI comes back into the frameset, with the Accounts tab on the right."""
		import hashlib
		import hmac
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		self.app.acl_users.userFolderAddUser("rootadmin", "root-secret", ["Manager"], [])
		transaction.commit()
		token = hmac.new(self.sp._csrf_key.encode(), b"rootadmin", hashlib.sha256).hexdigest()
		body = urlencode({"account_id": "main_x", "_authenticator": token}).encode()
		response = self.publish(f"{self.base}/manage_connectAccount", basic="rootadmin:root-secret",
			request_method="POST", stdin=io.BytesIO(body),
			env={"CONTENT_TYPE": "application/x-www-form-urlencoded", "CONTENT_LENGTH": str(len(body))})
		self.assertEqual(response.getStatus(), 302)
		back = urlsplit(mock.authorize(response.getHeader("Location")))
		response = self.publish(f"{self.base}/oauth_callback?{back.query}", basic="rootadmin:root-secret")
		location = urlsplit(response.getHeader("Location"))
		self.assertEqual(location.path, "/manage")
		came_from = urlsplit(parse_qs(location.query)["came_from"][0])
		self.assertEqual(came_from.path, f"{self.base}/manage_accounts")
		self.assertEqual(parse_qs(came_from.query), {"connected": ["main_x"]})
		frameset = self.publish(f"/manage?{location.query}", basic="rootadmin:root-secret").getBody().decode()
		self.assertIn(f"{self.base}/manage_accounts?connected=main_x", frameset)

	def test_x_connect(self):
		mock = MockX()
		self.mocks.append(mock)
		page = self.add_x(mock).getBody().decode()
		self.assertIn("connected as @testaccount", page)
		self.assertIn(f"{self.sp.absolute_url()}/oauth_callback", page)
		self.assertNotIn(self.sp._tokens["main_x"]["access_token"], page)
		self.assertNotIn(self.sp._tokens["main_x"]["refresh_token"], page)
		self.assertTrue(self.sp.accounts()[0]["configured"])
		test = self.post_form("manage_testAccount", {"account_id": "main_x"}).getBody().decode()
		self.assertIn("logged in as @testaccount", test)
		self.post_form("manage_disconnectAccount", {"account_id": "main_x"})
		self.assertNotIn("main_x", self.sp._tokens)
		self.assertEqual(len(mock.revoked), 2)

	def test_x_connect_refused(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		response = self.post_form("manage_connectAccount", {"account_id": "main_x"})
		back = mock.authorize(response.getHeader("Location"))
		self.assertIn("unknown or expired", self.callback(back.replace("state=", "state=x")).getBody().decode())
		self.assertEqual(self.callback(back, basic=None).getStatus(), 401)
		self.folder.acl_users.userFolderAddUser("other", "other-secret", ["Manager"], [])
		self.assertIn("unknown or expired", self.callback(back, basic="other:other-secret").getBody().decode())
		response = self.post_form("manage_connectAccount", {"account_id": "main_x"})
		state = parse_qs(urlsplit(response.getHeader("Location")).query)["state"][0]
		page = self.callback(f"http://x/social_publisher/oauth_callback?state={state}&error=access_denied"
			"&error_description=%3Cscript%3Ealert(1)%3C/script%3E").getBody().decode()
		self.assertIn("not authorized", page)
		self.assert_clean(page)

	def test_x_callback_override(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		other = "https://example.org/social_publisher/oauth_callback"
		fields = {"account_id": "main_x", "account_title": "X", "account_enabled": "1", "account_default": "1",
			"f_client_id": X_CLIENT["client_id"], "f_api_base": mock.url, "f_authorize_url": mock.authorize_url,
			"f_callback_url": other}
		page = self.post_form("manage_editAccount", fields).getBody().decode()
		self.assertIn(other, page)
		self.assertIn('<details class="mt-2">', page)
		self.assertNotIn('<details class="mt-2" open>', page)
		response = self.post_form("manage_connectAccount", {"account_id": "main_x"})
		back = mock.authorize(response.getHeader("Location"))
		self.assertTrue(back.startswith(other + "?"))
		page = self.post_form("manage_finishConnect", {"address": back}).getBody().decode()
		self.assertIn("connected as @testaccount", page)

	def test_connected_message_not_from_address(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		page = self.get("manage_accounts?connected=%3Cscript%3Ealert(1)%3C/script%3E").getBody().decode()
		self.assert_clean(page)
		self.assertNotIn("alert(1)", page)
		self.assertIn("main_x: connected as @testaccount", self.get("manage_accounts?connected=main_x").getBody().decode())
		self.assertIn('action="manage_connectAccount" method="post" target="_blank"',
			self.get("manage_accounts?account=main_x").getBody().decode())

	def test_compose_accounts_unticked_and_property_labels(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		page = self.get("manage_compose").getBody().decode()
		self.assertIn('id="acc-all"', page)
		self.assertIn('id="text-count"', page)
		self.assertNotIn(" checked>", page)
		page = self.post_form("manage_composeAction", {"text": "x", "do": "check"}).getBody().decode()
		self.assertIn("alert-danger", page)
		page = self.get("manage_propertiesForm").getBody().decode()
		self.assertIn('title="When ticked, posts are only checked and logged, never sent.', page)
		self.assertNotIn("Dry run:", page)

	def test_credits_tab(self):
		page = self.get("manage_credits").getBody().decode()
		self.assertIn("Hugo Ramos", page)
		self.assertIn("Zope Public License (ZPL), Version 2.1", page)
		self.assertIn("Zope Public License (ZPL) Version 2.1", page)
		self.assertIn('href="manage_credits"', page)
		self.assertIn({"label": "About", "action": "manage_credits"}, SocialPublisher.manage_options)
		self.assertIn("Copyright (c) 2017, 2020 Pieter Wuille", page)
		self.assertIn("Special thanks", page)
		self.assertIn("creator of Nostr", page)
		self.assertIn("npub.world", page)
		self.assertIn("The above copyright notice and this permission notice shall be included", page)

	def test_counter_uses_each_platforms_own_limit(self):
		from Products.SocialPublisher import registry
		from Products.SocialPublisher.platforms.base import Platform

		class Tiny(Platform):
			"""A platform added later, with its own limit and its own way of counting."""
			id = "tiny"
			title = "Tiny"
			max_length = 50
			fields = ()

			def validate(self):
				pass

			def check(self, text, link=None):
				length = 2 * len(text or "")
				return {"ok": length <= 50, "length": length, "max_length": 50, "warnings": []}

		found, errors = registry.platforms()
		found["tiny"] = Tiny
		self.addCleanup(found.pop, "tiny")
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		self.sp._set_account("tiny_one", {"platform": "tiny", "title": "Tiny", "enabled": True, "default": False, "settings": {}})
		count = lambda fields: json.loads(self.post_form("manage_countText", fields).getBody())
		data = count([("text", "Hello there"), ("link", ""), ("accounts:list", "main_x"), ("accounts:list", "tiny_one")])
		self.assertEqual((data["tightest"]["platform"], data["tightest"]["used"], data["tightest"]["left"]), ("Tiny", 22, 28))
		self.assertIn("max 50 characters", self.get("manage_compose").getBody().decode())
		data = count([("text", "Hello there"), ("link", "https://example.org/a"), ("accounts:list", "main_x")])
		self.assertEqual((data["tightest"]["platform"], data["tightest"]["used"], data["tightest"]["max"]), ("X (Twitter)", 35, 280))
		self.assertTrue(data["chosen"])
		self.assertEqual(self.post_form("manage_countText", {"text": "x"}, token=False).getStatus(), 403)

	def test_x_premium_limit(self):
		mock = self.paid_x()
		compose = self.get("manage_compose").getBody().decode()
		self.assertIn("max 280 characters", compose)
		long_text = "a" * 1000
		entry = self.sp.post(long_text, accounts=["main_x"])
		self.assertEqual(entry["results"]["main_x"]["status"], "failed")
		self.assertIn("too long for X: 1000 of 280", entry["results"]["main_x"]["error"])
		mock.subscription = "Premium"
		page = self.post_form("manage_testAccount", {"account_id": "main_x"}).getBody().decode()
		self.assertIn("subscription: Premium, longest post 25000 characters", page)
		self.assertEqual(self.sp._tokens["main_x"]["subscription_type"], "Premium")
		self.assertIn("max 25,000 characters (X Premium)", self.get("manage_compose").getBody().decode())
		count = json.loads(self.post_form("manage_countText", [("text", long_text), ("accounts:list", "main_x")]).getBody())
		self.assertEqual((count["tightest"]["max"], count["tightest"]["left"]), (25000, 24000))
		self.assertEqual(self.sp.post(long_text, accounts=["main_x"], force=True)["status"], "done")
		self.assertEqual(mock.posts[-1]["body"]["text"], long_text)
		count = json.loads(self.post_form("manage_countText", {"text": "abc"}).getBody())
		self.assertEqual((count["tightest"], count["chosen"], count["length"]), (None, False, 3))

	def test_new_account_not_default(self):
		self.post_form("manage_addAccount", {"platform": "nostr", "account_id": "fresh", "account_title": "Fresh"})
		self.assertFalse(self.sp._accounts["fresh"]["default"])
		self.assertTrue(self.sp._accounts["fresh"]["enabled"])
		page = self.get("manage_accounts?account=fresh").getBody().decode()
		self.assertIn('name="account_default" value="1"> used when no account is named', page)

	def draft_post(self, method, fields, files=(), user=None):
		"""POST like the Compose form; user=(name, password) for another user (own form token)."""
		import hmac as hmac_lib
		boundary = "draftboundary42"
		name = user[0] if user else ZopeTestCase.user_name
		token = hmac_lib.new(self.sp._csrf_key.encode(), name.encode(), hashlib.sha256).hexdigest()
		parts = []
		for key, value in list(fields) + [("_authenticator", token)]:
			parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
		for key, filename, content_type, data in files:
			parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
				f"Content-Type: {content_type}\r\n\r\n").encode() + data + b"\r\n")
		body = b"".join(parts) + f"--{boundary}--\r\n".encode()
		return self.publish(
			f"{self.base}/{method}", basic=":".join(user) if user else AUTH, request_method="POST", stdin=io.BytesIO(body),
			env={"CONTENT_TYPE": f"multipart/form-data; boundary={boundary}", "CONTENT_LENGTH": str(len(body))},
		)

	def test_draft_follows_the_user(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		self.folder.acl_users.userFolderAddUser("other", "secret-pw", ["Manager"], [])
		fields = [("text", "Half written <b>idea</b>"), ("link", "https://example.org/x"), ("when", "2027/01/02 10:00"),
			("accounts:list", "main_x"), ("media_urls", "https://example.org/a.png"), ("media_alt", "An A")]
		answer = json.loads(self.draft_post("manage_saveDraft", fields).getBody())
		self.assertTrue(answer["saved"])
		page = self.get("manage_compose").getBody().decode()
		self.assertIn("Half written &lt;b&gt;idea&lt;/b&gt;", page)
		self.assertIn('value="main_x" checked', page)
		self.assertIn("2027/01/02 10:00", page)
		self.assertIn("Draft saved", page)
		other = self.get("manage_compose", basic="other:secret-pw").getBody().decode()
		self.assertNotIn("Half written", other)
		self.draft_post("manage_saveDraft", [("text", "Other's draft")], user=("other", "secret-pw"))
		self.assertIn("Half written", self.get("manage_compose").getBody().decode())
		self.assertEqual(len(self.sp._drafts), 2)

	def test_draft_keeps_files_until_posted(self):
		from mock_media import PNG
		mock = self.paid_x()
		self.sp.manage_changeProperties(dry_run=True)
		fields = [("text", "With a file"), ("accounts:list", "main_x"), ("media_alt", "A dot"), ("do", "check")]
		self.draft_post("manage_composeAction", fields, [("media_files:list", "dot.png", "image/png", PNG)])
		[attached] = self.sp._get_draft()["files"]
		key = attached["key"]
		page = self.get("manage_compose").getBody().decode()
		self.assertIn("Attached to your draft", page)
		self.assertIn("dot.png", page)
		self.assertIn("With a file", page)
		fields[-1] = ("do", "post")
		self.draft_post("manage_composeAction", fields)
		self.assertIn(key, self.sp._media)
		self.assertEqual(self.sp._get_draft()["files"][0]["key"], key)
		dry = self.sp.history(1)[0]
		self.assertEqual(dry["media"][0]["key"], key)
		self.sp.deleteEntry(dry["id"])
		self.assertIn(key, self.sp._media)
		self.sp.manage_changeProperties(dry_run=False)
		page = self.draft_post("manage_composeAction", fields).getBody().decode()
		self.assertIn(": done.", page)
		self.assertEqual(self.sp._get_draft(), {})
		self.assertNotIn("With a file", page)
		media_id = mock.posts[-1]["body"]["media"]["media_ids"][0]
		self.assertEqual(mock.media[media_id]["data"], PNG)
		self.assertIn(key, self.sp._media)
		self.sp.deleteEntry(self.sp.history(1)[0]["id"])
		self.assertNotIn(key, self.sp._media)

	def test_draft_remove_file_and_discard(self):
		from mock_media import PNG
		self.paid_x()
		fields = [("text", "x"), ("accounts:list", "main_x"), ("do", "check")]
		self.draft_post("manage_composeAction", fields, [("media_files:list", "a.png", "image/png", PNG),
			("media_files:list", "b.png", "image/png", PNG + b"b")])
		first, second = self.sp._get_draft()["files"]
		self.draft_post("manage_composeAction", fields + [("remove_files:list", first["key"])])
		self.assertEqual([f["key"] for f in self.sp._get_draft()["files"]], [second["key"]])
		self.assertNotIn(first["key"], self.sp._media)
		page = self.draft_post("manage_discardDraft", []).getBody().decode()
		self.assertIn("Draft discarded.", page)
		self.assertEqual(self.sp._get_draft(), {})
		self.assertNotIn(second["key"], self.sp._media)

	def test_draft_follows_account_rename(self):
		self.paid_x()
		self.draft_post("manage_saveDraft", [("text", "t"), ("accounts:list", "main_x")])
		self.post_form("manage_renameAccount", {"account_id": "main_x", "new_id": "anna_x"})
		self.assertEqual(self.sp._get_draft()["accounts"], ["anna_x"])

	def test_telegram_through_compose(self):
		from mock_media import PNG
		from mock_telegram import TOKEN
		from mock_telegram import MockTelegram
		mock = MockTelegram()
		self.mocks.append(mock)
		self.sp.manage_changeProperties(dry_run=False)
		self.post_form("manage_addAccount", {"platform": "telegram", "account_id": "tg", "account_title": "Channel"})
		self.post_form("manage_editAccount", {"account_id": "tg", "account_title": "Channel", "account_enabled": "1",
			"f_bot_token": TOKEN, "f_chat_id": "@annatest", "f_api_base": mock.url, "f_link_preview": "1"})
		page = self.get("manage_accounts").getBody().decode()
		self.assertIn('href="https://t.me/annatest"', page)
		self.assertNotIn(TOKEN, page)
		self.assertIn("can post to", self.post_form("manage_testAccount", {"account_id": "tg"}).getBody().decode())
		self.assertIn("max 4,096 characters", self.get("manage_compose").getBody().decode())
		fields = [("text", "Photo for the channel"), ("accounts:list", "tg"), ("do", "post")]
		page = self.draft_post("manage_composeAction", fields, [("media_files:list", "dot.png", "image/png", PNG)]).getBody().decode()
		self.assertIn(": done.", page)
		method, sent, files = mock.posts[-1]
		self.assertEqual((method, sent["caption"], files["photo"][2]), ("sendPhoto", "Photo for the channel", PNG))
		entry = self.sp.history(1)[0]
		self.assertTrue(entry["results"]["tg"]["url"].startswith("https://t.me/annatest/"))
		self.assertEqual(self.sp._get_draft(), {})
		self.assertEqual(self.sp.spending(), [])

	def test_linkedin_connect_and_post(self):
		from mock_linkedin import CLIENT as LI_CLIENT
		from mock_linkedin import MockLinkedIn
		mock = MockLinkedIn()
		self.mocks.append(mock)
		self.sp.manage_changeProperties(dry_run=False)
		self.post_form("manage_addAccount", {"platform": "linkedin", "account_id": "li", "account_title": "Anna on LinkedIn"})
		self.post_form("manage_editAccount", {"account_id": "li", "account_title": "Anna on LinkedIn", "account_enabled": "1",
			"f_client_id": LI_CLIENT[0], "f_client_secret": LI_CLIENT[1], "f_api_base": mock.url, "f_auth_base": mock.url,
			"f_api_version": "202611"})
		response = self.post_form("manage_connectAccount", {"account_id": "li"})
		page = self.callback(mock.authorize(response.getHeader("Location"))).getBody().decode()
		self.assertIn("connected as Anna &lt;Test&gt; until", page)
		self.assertIn("max 3,000 characters", self.get("manage_compose").getBody().decode())
		entry = self.sp.post("Hello LinkedIn (test)", accounts=["li"])
		self.assertEqual(entry["status"], "done")
		self.assertEqual(mock.posts[0]["commentary"], "Hello LinkedIn \\(test\\)")
		self.assertTrue(entry["results"]["li"]["url"].startswith("https://www.linkedin.com/feed/update/urn:li:share:"))

	def test_instagram_downloads_uploaded_file(self):
		import time as time_module
		from mock_meta import APP as META_APP
		from mock_meta import MockMeta
		from Products.SocialPublisher.platforms.meta import Instagram
		mock = MockMeta()
		self.mocks.append(mock)
		Instagram.poll_seconds = 0.01
		self.addCleanup(setattr, Instagram, "poll_seconds", 3)
		self.sp.manage_changeProperties(dry_run=False, public_address="https://example.org/social_publisher")
		self.post_form("manage_addAccount", {"platform": "instagram", "account_id": "ig", "account_title": "Insta"})
		self.post_form("manage_editAccount", {"account_id": "ig", "account_title": "Insta", "account_enabled": "1",
			"f_app_id": META_APP[0], "f_app_secret": META_APP[1], "f_graph_base": mock.url, "f_dialog_base": mock.url,
			"f_graph_version": "v27.0"})
		response = self.post_form("manage_connectAccount", {"account_id": "ig"})
		page = self.callback(mock.authorize(response.getHeader("Location"))).getBody().decode()
		self.assertIn("connected as Anna Test, Page Anna &lt;Page&gt;", page)
		jpeg = b"\xff\xd8\xff\xe0" + b"j" * 500
		fields = [("text", "Insta test"), ("accounts:list", "ig"), ("do", "post")]
		page = self.draft_post("manage_composeAction", fields, [("media_files:list", "cat.jpg", "image/jpeg", jpeg)]).getBody().decode()
		self.assertIn(": done.", page)
		url = mock.published[0]["image_url"]
		self.assertTrue(url.startswith("https://example.org/social_publisher/media_file?k="))
		query = urlsplit(url).query
		response = self.publish(f"{self.base}/media_file?{query}", basic=None)
		self.assertEqual((response.getStatus(), response.getHeader("Content-Type")), (200, "image/jpeg"))
		self.assertTrue(response.getOutput().endswith(b"\r\n\r\n" + jpeg))
		self.assertEqual(response.getHeader("Cache-Control"), "private, no-store")
		params = parse_qs(query)
		key, expires, signature = params["k"][0], params["e"][0], params["s"][0]
		for bad in (f"k={key}&e={expires}&s={'0' * 40}", f"k={key}&e={int(expires) + 1}&s={signature}",
				f"k=other&e={expires}&s={signature}", f"k={key}&e=x&s={signature}", "k=&e=&s="):
			with self.subTest(bad=bad):
				self.assertEqual(self.publish(f"{self.base}/media_file?{bad}", basic=None).getStatus(), 404)
		old = int(time_module.time()) - 10
		self.assertEqual(self.publish(f"{self.base}/media_file?k={key}&e={old}&s={self.sp._media_signature(key, old)}",
			basic=None).getStatus(), 404)
		self.sp.manage_changeProperties(public_address="")
		self.assertEqual(self.sp._public_file(b"x", "image/jpeg"), "")

	def test_share_on_facebook(self):
		self.post_form("manage_addAccount", {"platform": "telegram", "account_id": "tg", "account_title": "Channel"})
		self.assertIn('id="share-facebook"', self.get("manage_compose").getBody().decode())
		self.sp.post("Shared text", link="https://example.org/a?b=1&c=<x>", accounts=["tg"], dry_run=True)
		page = self.get("manage_log").getBody().decode()
		self.assertIn('href="https://www.facebook.com/sharer/sharer.php?u=https%3A%2F%2Fexample.org%2Fa%3Fb%3D1%26c%3D%3Cx%3E"', page)

	def test_bluesky_through_compose(self):
		from mock_bluesky import APP_PASSWORD
		from mock_bluesky import HANDLE
		from mock_bluesky import MockBluesky
		mock = MockBluesky()
		self.mocks.append(mock)
		self.sp.manage_changeProperties(dry_run=False)
		self.post_form("manage_addAccount", {"platform": "bluesky", "account_id": "bsky", "account_title": "Bluesky"})
		self.post_form("manage_editAccount", {"account_id": "bsky", "account_title": "Bluesky", "account_enabled": "1",
			"f_handle": HANDLE, "f_app_password": APP_PASSWORD, "f_service": mock.url, "f_viewer_url": "https://bsky.app",
			"f_link_card": "1"})
		page = self.get("manage_accounts").getBody().decode()
		self.assertIn(f'href="https://bsky.app/profile/{HANDLE}"', page)
		self.assertNotIn(APP_PASSWORD, page)
		self.assertIn("max 300 characters", self.get("manage_compose").getBody().decode())
		entry = self.sp.post("Hello Bluesky 👍🏽 #zope", accounts=["bsky"])
		self.assertEqual(entry["status"], "done")
		self.assertEqual(mock.records[0]["facets"][0]["features"][0]["tag"], "zope")
		self.assertTrue(entry["results"]["bsky"]["url"].startswith(f"https://bsky.app/profile/{HANDLE}/post/"))

	def test_same_file_attached_once(self):
		from mock_media import PNG
		self.post_form("manage_addAccount", {"platform": "telegram", "account_id": "tg", "account_title": "Channel"})
		fields = [("text", "Same file"), ("accounts:list", "tg"), ("do", "check")]
		self.draft_post("manage_composeAction", fields, [("media_files:list", "1.png", "image/png", PNG)])
		self.draft_post("manage_composeAction", fields, [("media_files:list", "1.png", "image/png", PNG),
			("media_files:list", "copy.png", "image/png", PNG)])
		files = self.sp._get_draft()["files"]
		self.assertEqual([f["filename"] for f in files], ["1.png"])
		self.assertEqual(len(self.sp._media), 1)
		other = PNG + b"x"
		self.draft_post("manage_composeAction", fields, [("media_files:list", "2.png", "image/png", other)])
		self.assertEqual([f["filename"] for f in self.sp._get_draft()["files"]], ["1.png", "2.png"])

	def test_late_autosave_cannot_restore_a_posted_draft(self):
		import re as re_module
		from mock_telegram import TOKEN
		from mock_telegram import MockTelegram
		mock = MockTelegram()
		self.mocks.append(mock)
		self.sp.manage_changeProperties(dry_run=False)
		self.post_form("manage_addAccount", {"platform": "telegram", "account_id": "tg", "account_title": "Channel"})
		self.post_form("manage_editAccount", {"account_id": "tg", "account_title": "Channel", "account_enabled": "1",
			"f_bot_token": TOKEN, "f_chat_id": "@annatest", "f_api_base": mock.url, "f_link_preview": "1"})
		page = self.get("manage_compose").getBody().decode()
		self.assertNotIn("Your unsent draft", page)
		gen = re_module.search(r'name="draft_gen" value="([0-9a-f]+)"', page).group(1)
		fields = {"text": "Old text", "link": "https://example.org", "accounts:list": "tg", "draft_gen": gen}
		self.assertIn('"saved": "', self.post_form("manage_saveDraft", fields).getBody().decode())
		page = self.get("manage_compose").getBody().decode()
		self.assertIn("Your unsent draft from", page)
		self.assertIn("text \u201cOld text\u201d, link https://example.org", page)
		self.assertIn(f'name="draft_gen" value="{gen}"', page)
		post = [("text", "Old text"), ("link", "https://example.org"), ("accounts:list", "tg"), ("do", "post"), ("draft_gen", gen)]
		self.assertIn(": done.", self.draft_post("manage_composeAction", post).getBody().decode())
		self.assertEqual(self.sp._get_draft(), {})
		late = self.post_form("manage_saveDraft", fields).getBody().decode()
		self.assertEqual(json.loads(late), {"saved": "", "stale": True})
		self.assertEqual(self.sp._get_draft(), {})
		page = self.get("manage_compose").getBody().decode()
		self.assertNotIn("Your unsent draft", page)
		new_gen = re_module.search(r'name="draft_gen" value="([0-9a-f]+)"', page).group(1)
		self.assertNotEqual(new_gen, gen)
		self.post_form("manage_saveDraft", dict(fields, text="New text", draft_gen=new_gen))
		self.assertEqual(self.sp._get_draft()["text"], "New text")

	def test_check_warns_instagram_without_media(self):
		self.post_form("manage_addAccount", {"platform": "instagram", "account_id": "ig", "account_title": "Insta"})
		self.post_form("manage_addAccount", {"platform": "telegram", "account_id": "tg", "account_title": "Channel"})
		result = self.sp.check("Text only", accounts=["ig", "tg"])
		self.assertFalse(result["ig"]["ok"])
		self.assertIn("Instagram needs at least one image or video: add one, or untick this account", result["ig"]["warnings"])
		self.assertFalse(any("image or video" in w for w in result["tg"]["warnings"]))
		fields = [("text", "Text only"), ("accounts:list", "ig"), ("do", "check")]
		page = self.draft_post("manage_composeAction", fields).getBody().decode()
		self.assertIn("Instagram needs at least one image or video", page)
		with_image = self.sp.check("With image", accounts=["ig"], media=[{"url": "https://example.org/a.jpg"}])
		self.assertFalse(any("needs at least one image" in w for w in with_image["ig"]["warnings"]))

	def test_disable_and_enable_selected(self):
		for aid in ("one", "two", "three"):
			self.post_form("manage_addAccount", {"platform": "telegram", "account_id": aid, "account_title": aid.title()})
		page = self.get("manage_accounts").getBody().decode()
		self.assertIn('id="acc-select-all"', page)
		self.assertIn('name="accounts:list" value="two"', page)
		page = self.post_form("manage_setAccountsEnabled", [("accounts:list", "one"), ("accounts:list", "two"),
			("accounts:list", "nonexistent"), ("bulk_action", "disable")]).getBody().decode()
		self.assertIn("Disabled: one, two.", page)
		self.assertEqual({a: self.sp._accounts[a]["enabled"] for a in ("one", "two", "three")},
			{"one": False, "two": False, "three": True})
		page = self.post_form("manage_setAccountsEnabled", [("accounts:list", "two"), ("bulk_action", "enable")]).getBody().decode()
		self.assertIn("Enabled: two.", page)
		self.assertTrue(self.sp._accounts["two"]["enabled"])
		self.assertIn("Tick at least one account.", self.post_form("manage_setAccountsEnabled", [("bulk_action", "disable")]).getBody().decode())
		self.assertIn("Unknown action.", self.post_form("manage_setAccountsEnabled", [("accounts:list", "one"), ("bulk_action", "drop")]).getBody().decode())
		denied = self.post_form("manage_setAccountsEnabled", [("accounts:list", "two"), ("bulk_action", "disable")], token=False)
		self.assertNotEqual(denied.getStatus(), 200)
		self.assertTrue(self.sp._accounts["two"]["enabled"])

	def test_queued_post_not_sent_after_disable(self):
		from mock_telegram import TOKEN
		from mock_telegram import MockTelegram
		mock = MockTelegram()
		self.mocks.append(mock)
		self.sp.manage_changeProperties(dry_run=False)
		self.post_form("manage_addAccount", {"platform": "telegram", "account_id": "tg", "account_title": "Channel"})
		self.post_form("manage_editAccount", {"account_id": "tg", "account_title": "Channel", "account_enabled": "1",
			"f_bot_token": TOKEN, "f_chat_id": "@annatest", "f_api_base": mock.url, "f_link_preview": "1"})
		import time as time_module
		entry_id = self.sp.queue("Later", accounts=["tg"], when=time_module.time() + 3600)
		self.post_form("manage_setAccountsEnabled", [("accounts:list", "tg"), ("bulk_action", "disable")])
		self.sp._entries[entry_id]["results"]["tg"]["next_ts"] = 0
		self.sp._entries[entry_id] = dict(self.sp._entries[entry_id], when_ts=0)
		self.sp.process_queue()
		result = self.sp.getEntry(entry_id)["results"]["tg"]
		self.assertEqual(result["status"], "failed")
		self.assertIn("disabled", result["error"])
		self.assertEqual(mock.posts, [])

	def test_accounts_list_then_settings(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		page = self.get("manage_accounts").getBody().decode()
		self.assertIn('<a href="manage_accounts?account=main_x">', page)
		self.assertIn("Add account", page)
		self.assertNotIn('action="manage_editAccount"', page)
		page = self.get("manage_accounts?account=main_x").getBody().decode()
		self.assertIn('action="manage_editAccount"', page)
		self.assertIn("All accounts", page)
		self.assertNotIn("Add account", page)
		page = self.get("manage_accounts?account=%3Cb%3Enope").getBody().decode()
		self.assert_clean(page)
		self.assertIn("Unknown account.", page)
		page = self.post_form("manage_renameAccount", {"account_id": "main_x", "new_id": "anna_x"}).getBody().decode()
		self.assertIn('<input type="hidden" name="account_id" value="anna_x">', page)
		page = self.post_form("manage_deleteAccount", {"account_id": "anna_x", "confirm": "1"}).getBody().decode()
		self.assertIn("No accounts yet", page)

	def test_x_connect_by_paste(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		self.post_form("manage_disconnectAccount", {"account_id": "main_x"})
		response = self.post_form("manage_connectAccount", {"account_id": "main_x"})
		back = mock.authorize(response.getHeader("Location"))
		page = self.post_form("manage_finishConnect", {"address": back}).getBody().decode()
		self.assertIn("connected as @testaccount", page)
		page = self.post_form("manage_finishConnect", {"address": back}).getBody().decode()
		self.assertIn("unknown or expired", page)

	def test_x_refresh_saved_even_if_request_fails(self):
		mock = MockX(expires_in=60)
		self.mocks.append(mock)
		self.add_x(mock)
		self.sp.manage_changeProperties(dry_run=False)
		transaction.commit()
		first = dict(self.sp._tokens["main_x"])
		entry = self.sp.post("After a refresh")
		self.assertEqual(entry["status"], "done")
		transaction.abort()
		self.sp._p_jar.sync()
		second = dict(self.sp._tokens["main_x"])
		self.assertNotEqual(second["refresh_token"], first["refresh_token"])
		self.assertIn(second["refresh_token"], mock.refresh)
		self.assertEqual(second["username"], "testaccount")
		self.assertEqual(self.sp.post("Second, another refresh", force=True)["status"], "done")

	def test_x_unknown_not_resent(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock)
		mock.mode = "drop"
		self.sp.manage_changeProperties(dry_run=False)
		entry = self.sp.post("Will drop")
		self.assertEqual(entry["results"]["main_x"]["status"], "unknown")
		self.assertEqual(self.sp.process_queue(), 0)
		self.assertEqual(len(mock.posts), 1)
		self.assertNotIn("{'", self.get("manage_log").getBody().decode())
		entry = self.sp.markDone(entry["id"], "main_x", "123")
		self.assertEqual(entry["status"], "done")

	def test_budget(self):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock, budget="0.3")
		self.sp.manage_changeProperties(dry_run=False)
		self.assertEqual(self.sp.post("One", "https://example.org/1")["status"], "done")
		self.assertIn("HTTP status: 201", self.get("manage_log").getBody().decode())
		entry = self.sp.post("Two", "https://example.org/2")
		self.assertEqual(entry["results"]["main_x"]["error_type"], "BudgetError")
		self.assertEqual(len(mock.posts), 1)

	def test_hostile_values_in_every_page(self):
		blocked = self.relay("blocked")
		hostile_title = HOSTILE[1] + HOSTILE[0]
		self.add_nostr("main_nostr", [blocked.url, HOSTILE[0], "javascript:alert(1)"], title=hostile_title)
		accounts_page = self.get("manage_accounts").getBody().decode()
		self.assert_clean(accounts_page)
		self.assertIn("&lt;script&gt;", accounts_page)
		self.post_form("manage_editAccount", {
			"account_id": "main_nostr", "account_title": hostile_title, "account_enabled": "1", "account_default": "1",
			"f_relays": blocked.url, "f_min_ok": "1", "f_index_relays": blocked.url,
			"f_viewer_url": "javascript:alert(1)//",
		})
		self.sp.manage_changeProperties(dry_run=False)
		text = " ".join(HOSTILE)
		pages = [
			self.post_form("manage_composeAction", {"text": text, "link": HOSTILE[1], "accounts:list": "main_nostr", "do": "check"}),
			self.post_form("manage_composeAction", {"text": text, "link": "javascript:alert(1)", "accounts:list": "main_nostr", "do": "post"}),
			self.post_form("manage_testAccount", {"account_id": "main_nostr"}),
			self.post_form("manage_accountAction", {"account_id": "main_nostr", "action_id": "import_relays"}),
			self.post_form("manage_addAccount", {"platform": "nostr", "account_id": HOSTILE[0]}),
			self.get("manage_log"),
			self.get("manage_compose"),
			self.get("manage_accounts"),
		]
		for response in pages:
			self.assert_clean(response.getBody().decode())
		self.assertIn("blocked: &lt;script&gt;not welcome&lt;/script&gt;", pages[5].getBody().decode())

	def test_readme_queue_runner(self):
		"""The cron recipe of README "Queued posts", step by step."""
		relay = self.relay()
		self.add_nostr("main_nostr", [relay.url])
		self.sp.manage_changeProperties(dry_run=False)
		self.folder._addRole("SocialPublisherRunner")
		self.folder.manage_addProduct["PythonScripts"].manage_addPythonScript("run_social_queue")
		script = self.folder.run_social_queue
		script.ZPythonScript_edit("", 'return "sent: %d" % context.social_publisher.process_queue()\n')
		script.manage_proxy(roles=["Manager"])
		script.manage_permission("View", roles=["Manager", "SocialPublisherRunner"], acquire=0)
		self.folder.acl_users.userFolderAddUser("queue_runner", "runner-secret", ["SocialPublisherRunner"], [])
		self.folder.acl_users.userFolderAddUser("editor", "editor-secret", ["Authenticated"], [])
		entry_id = self.sp.queue("Later", when=time.time() + 2)
		transaction.commit()
		self.assertEqual(relay.received, [])
		time.sleep(2.5)
		url = "/" + script.absolute_url(1)
		self.assertEqual(self.publish(url).getStatus(), 401)
		self.assertEqual(self.publish(url, basic="editor:editor-secret").getStatus(), 401)
		response = self.publish(url, basic="queue_runner:runner-secret")
		self.assertEqual(response.getStatus(), 200)
		self.assertEqual(response.getBody().decode(), "sent: 1")
		self.sp._p_jar.sync()
		self.assertEqual(self.sp._entries[entry_id]["status"], "done")
		self.assertEqual(len(relay.received), 1)
		self.assertEqual(self.publish(url, basic="queue_runner:runner-secret").getBody().decode(), "sent: 0")

	def test_readme_dtml(self):
		"""README: a DTML Method with proxy role Manager can queue; DTML cannot read the keys."""
		self.add_nostr("main_nostr", ["wss://relay.example"])
		self.folder.manage_addDTMLMethod("announce", file=(
			"<dtml-call \"social_publisher.queue('Our new opening hours', link='https://example.org/hours/')\">ok"
		))
		self.folder.announce.manage_proxy(roles=["Manager"])
		self.folder.manage_addDTMLMethod("snoop", file="<dtml-var \"social_publisher._secrets\">")
		self.folder.snoop.manage_proxy(roles=["Manager"])
		self.logout()
		self.assertEqual(self.folder.announce(self.folder, self.app.REQUEST), "ok")
		self.setRoles(["Manager"])
		self.assertEqual(self.sp.history(1)[0]["status"], "dry-run")
		self.logout()
		with self.assertRaises(Exception) as caught:
			self.folder.snoop(self.folder, self.app.REQUEST)
		self.assertIn("_secrets", str(caught.exception))
		self.assertNotIn("nsec1", str(caught.exception))

	def test_compose_keeps_values_and_date(self):
		relay = self.relay()
		self.add_nostr("one", [relay.url])
		self.add_nostr("two", [relay.url])
		page = self.post_form("manage_composeAction", [("text", "Kept <b>"), ("accounts:list", "two"), ("when", "2030/01/02 03:04"),
			("do", "check")]).getBody().decode()
		self.assertIn('value="two" checked', page)
		self.assertNotIn('value="one" checked', page)
		self.assertIn("Kept &lt;b&gt;", page)
		self.assertIn('value="2030/01/02 03:04"', page)
		self.assertLess(page.index('name="accounts:list"'), page.index('name="text"'))
		self.post_form("manage_composeAction", [("text", "Later"), ("accounts:list", "two"), ("when", "2030/01/02 03:04"), ("do", "queue")])
		entry = self.sp.history(1)[0]
		self.assertEqual(entry["when"], "2030-01-02T03:04:00Z")
		self.sp.manage_changeProperties(dry_run=False)
		self.post_form("manage_composeAction", [("text", "Later"), ("accounts:list", "two"), ("when", "2030/01/03"), ("do", "queue")])
		self.assertEqual(self.sp.history(1)[0]["when"], "2030-01-03T00:00:00Z")
		self.assertIn("2030/01/03 00:00 UTC", self.get("manage_log").getBody().decode())
		page = self.post_form("manage_composeAction", [("text", "Bad"), ("accounts:list", "two"), ("when", "03-01-2030"), ("do", "queue")]).getBody().decode()
		self.assertIn("yyyy/mm/dd", page)

	def paid_x(self, budget="0"):
		mock = MockX()
		self.mocks.append(mock)
		self.add_x(mock, budget=budget)
		self.sp.manage_changeProperties(dry_run=False)
		return mock

	def test_balance_stops_x_below_minimum(self):
		mock = self.paid_x()
		mock.balance = 0.75
		entry = self.sp.post("Low balance", accounts=["main_x"])
		r = entry["results"]["main_x"]
		self.assertEqual(r["status"], "failed")
		self.assertIn("0.75 USD, below the minimum of 1.00", r["error"])
		self.assertEqual(mock.posts, [])
		self.assertEqual(self.sp.spending(), [])
		page = self.get("manage_accounting").getBody().decode()
		self.assertIn("Balance at X (Twitter)", page)
		self.assertIn("0.75 USD", page)
		self.assertIn("Posting stopped", page)
		page = self.get("manage_accounts?account=main_x").getBody().decode()
		self.assertIn("Balance at X (Twitter): 0.75 USD", page)
		self.assertIn("Posting stopped", page)
		listing = self.get("manage_accounts").getBody().decode()
		self.assertNotIn("Balance at", listing)
		self.assertIn('<td class="text-danger">\n\t\t\t\t\t\t\t\t\t0.75 USD', listing)
		self.assertIn("balance 0.75 USD: below the minimum of 1.00, posting stopped", self.get("manage_compose").getBody().decode())
		mock.balance = 5.0
		entry = self.sp.post("Enough balance", accounts=["main_x"])
		self.assertEqual(entry["status"], "done")
		self.assertIn("Posting allowed", self.get("manage_accounting").getBody().decode())
		self.sp.manage_changeProperties(min_balance_usd=0)
		mock.balance = 0.0
		calls = mock.balance_calls
		self.assertEqual(self.sp.post("No check", accounts=["main_x"])["status"], "done")
		self.assertEqual(mock.balance_calls, calls)

	def test_balance_unreadable_fails_closed(self):
		mock = self.paid_x()
		mock.balance = None
		entry = self.sp.post("No balance", accounts=["main_x"])
		self.assertEqual(entry["results"]["main_x"]["status"], "failed")
		self.assertIn("could not check the balance", entry["results"]["main_x"]["error"])
		self.assertEqual(mock.posts, [])
		page = self.get("manage_accounting").getBody().decode()
		self.assert_clean(page)
		self.assertIn("Balance not available", page)

	def test_balance_in_dry_run(self):
		mock = self.paid_x()
		self.sp.manage_changeProperties(dry_run=True)
		mock.balance = 0.2
		entry = self.sp.post("Dry", accounts=["main_x"])
		self.assertEqual(entry["results"]["main_x"]["status"], "failed")
		mock.balance = 3
		self.assertEqual(self.sp.post("Dry 2", accounts=["main_x"])["results"]["main_x"]["status"], "dry-run")

	def test_nostr_profile_link(self):
		relay = self.relay()
		self.add_nostr("main_nostr", [relay.url])
		from Products.SocialPublisher.lib import bech32 as b32
		from Products.SocialPublisher.lib import bip340
		npub = b32.npub(bip340.pubkey(b32.decode_key(TEST_NSEC, "nsec")))
		link = f'href="https://npub.world/{npub}"'
		self.assertIn(link, self.get("manage_accounts").getBody().decode())
		self.assertIn("n/a", self.get("manage_accounts").getBody().decode())
		self.assertIn(link, self.get("manage_accounts?account=main_nostr").getBody().decode())

	def test_reveal_hidden_value(self):
		relay = self.relay()
		self.add_nostr("main_nostr", [relay.url])
		page = self.get("manage_accounts?account=main_nostr").getBody().decode()
		self.assertIn('data-field="nsec"', page)
		self.assertNotIn(TEST_NSEC, page)
		response = self.post_form("manage_revealSecret", {"account_id": "main_nostr", "field_id": "nsec"})
		self.assertEqual(json.loads(response.getBody())["value"], TEST_NSEC)
		self.assertEqual(response.getHeader("Cache-Control"), "no-store")
		for fields in ({"account_id": "main_nostr", "field_id": "relays"}, {"account_id": "nope", "field_id": "nsec"}):
			response = self.post_form("manage_revealSecret", fields)
			self.assertEqual(response.getStatus(), 404)
			self.assertNotIn(TEST_NSEC, response.getBody().decode())
		response = self.post_form("manage_revealSecret", {"account_id": "main_nostr", "field_id": "nsec"}, token=False)
		self.assertEqual(response.getStatus(), 403)
		self.assertNotIn(TEST_NSEC, response.getBody().decode())
		response = self.get("manage_revealSecret?account_id=main_nostr&field_id=nsec")
		self.assertNotIn(TEST_NSEC, response.getBody().decode())

	def test_rename_account(self):
		mock = self.paid_x()
		entry = self.sp.post("Before rename", accounts=["main_x"])
		self.assertEqual(entry["status"], "done")
		page = self.post_form("manage_renameAccount", {"account_id": "main_x", "new_id": "company_x"}).getBody().decode()
		self.assertIn("renamed to company_x", page)
		self.assertNotIn("main_x", self.sp._accounts)
		self.assertIn("company_x", self.sp._tokens)
		self.assertIn("company_x", self.sp.getEntry(entry["id"])["results"])
		self.assertEqual(self.sp.spending()[0]["account"], "company_x")
		self.assertEqual(self.sp.post("After rename", accounts=["company_x"])["status"], "done")
		self.add_nostr("other", ["wss://relay.example"])
		page = self.post_form("manage_renameAccount", {"account_id": "other", "new_id": "company_x"}).getBody().decode()
		self.assertIn("exists already", page)
		page = self.post_form("manage_renameAccount", {"account_id": "other", "new_id": "Bad Id"}).getBody().decode()
		self.assertIn("may use a-z", page)

	def test_delete_entry_keeps_accounting(self):
		mock = self.paid_x(budget="0.3")
		entry = self.sp.post("Paid", "https://example.org/1")
		page = self.post_form("manage_deleteEntry", {"entry_id": str(entry["id"])}).getBody().decode()
		self.assertIn("Tick the confirmation box", page)
		page = self.post_form("manage_deleteEntry", {"entry_id": str(entry["id"]), "confirm": "1"}).getBody().decode()
		self.assertIn("deleted", page)
		self.assertNotIn(entry["id"], self.sp._entries)
		self.assertEqual(len(self.sp.spending()), 1)
		second = self.sp.post("Over budget", "https://example.org/2")
		self.assertEqual(second["results"]["main_x"]["error_type"], "BudgetError")
		stuck = self.sp.queue("Stuck")
		stuck_entry = copy.deepcopy(self.sp._entries[stuck])
		stuck_entry["results"]["main_x"]["status"] = "sending"
		self.sp._entries[stuck] = stuck_entry
		page = self.post_form("manage_deleteEntry", {"entry_id": str(stuck), "confirm": "1"}).getBody().decode()
		self.assertIn("being sent", page)

	def test_accounting_page(self):
		mock = self.paid_x()
		self.sp.post(HOSTILE[0] + " one", "https://example.org/a")
		self.sp.post("Two, no link")
		page = self.get("manage_accounting").getBody().decode()
		self.assert_clean(page)
		self.assertIn("0.215 USD", page)
		self.assertIn("2 paid posts", page)
		self.assertIn("&lt;script&gt;", page)
		self.assertIn(time.strftime("%Y/%m", time.gmtime()), page)
		mock.mode = "drop"
		self.sp.post("Unknown outcome")
		page = self.get("manage_accounting").getBody().decode()
		self.assertIn("result unknown", page)
		self.assertIn("Includes 0.015 USD", page)

	def test_ledger_built_on_upgrade(self):
		mock = self.paid_x()
		self.sp.post("Old paid post")
		del self.sp._ledger
		self.sp._schema_version = 3
		self.assertEqual(len(self.sp.spending()), 1)
		self.assertEqual(self.sp.spending()[0]["text"], "Old paid post")

	def post_multipart(self, method, fields, files):
		"""POST a multipart form with files [(field, filename, content type, bytes)], like a browser upload."""
		boundary = "testboundary7d93"
		parts = []
		for name, value in list(fields) + [("_authenticator", self.token())]:
			parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
		for name, filename, content_type, data in files:
			parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
				f"Content-Type: {content_type}\r\n\r\n").encode() + data + b"\r\n")
		body = b"".join(parts) + f"--{boundary}--\r\n".encode()
		return self.publish(
			f"{self.base}/{method}", basic=AUTH, request_method="POST", stdin=io.BytesIO(body),
			env={"CONTENT_TYPE": f"multipart/form-data; boundary={boundary}", "CONTENT_LENGTH": str(len(body))},
		)

	def media_accounts(self):
		from mock_media import Blossom
		x_mock = self.paid_x()
		self.sp.manage_changeProperties(dry_run=True)
		blossom = Blossom()
		relay = self.relay()
		self.mocks.append(blossom)
		self.add_nostr("main_nostr", [relay.url])
		self.sp._set_account("main_nostr", dict(self.sp._accounts["main_nostr"], settings=dict(
			self.sp._accounts["main_nostr"]["settings"], media_servers=[blossom.url])))
		return x_mock, blossom, relay

	def test_compose_upload_to_x_and_nostr(self):
		from mock_media import PNG
		x_mock, blossom, relay = self.media_accounts()
		fields = [("text", "With a photo"), ("accounts:list", "main_x"), ("accounts:list", "main_nostr"),
			("media_alt", "A red dot"), ("do", "post")]
		files = [("media_files:list", "dot.png", "image/png", PNG)]
		page = self.post_multipart("manage_composeAction", fields, files).getBody().decode()
		self.assertIn("uploaded when posting", page)
		self.assertIn(f"uploaded to {blossom.url}", page)
		self.assertEqual(x_mock.media, {})
		self.assertEqual(blossom.blobs, {})
		self.sp.manage_changeProperties(dry_run=False)
		page = self.post_multipart("manage_composeAction", fields, files).getBody().decode()
		self.assertIn(": done.", page)
		media_id = x_mock.posts[0]["body"]["media"]["media_ids"][0]
		self.assertEqual(x_mock.media[media_id]["data"], PNG)
		self.assertEqual(x_mock.media[media_id]["alt"], "A red dot")
		sha = hashlib.sha256(PNG).hexdigest()
		self.assertIn(sha, blossom.blobs)
		event = relay.received[0]
		self.assertIn(f"{blossom.url}/{sha}.png", event["content"])
		log = self.get("manage_log").getBody().decode()
		self.assertIn("dot.png", log)
		self.assertIn("Alt: A red dot", log)
		self.assertIn("0.020", self.get("manage_accounting").getBody().decode())

	def test_media_hostile_and_delete(self):
		from mock_media import PNG
		self.media_accounts()
		hostile = HOSTILE[0]
		fields = [("text", "Hostile"), ("accounts:list", "main_nostr"), ("media_alt", hostile), ("do", "post")]
		files = [("media_files:list", "<script>alert(1)</script>.png", "image/png", PNG)]
		page = self.post_multipart("manage_composeAction", fields, files).getBody().decode()
		self.assert_clean(page)
		log = self.get("manage_log").getBody().decode()
		self.assert_clean(log)
		self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;.png", log)
		entry = self.sp.history(1)[0]
		key = entry["media"][0]["key"]
		self.assertIn(key, self.sp._media)
		self.assert_clean(self.get("manage_compose").getBody().decode())
		self.post_form("manage_deleteEntry", {"entry_id": str(entry["id"]), "confirm": "1"})
		self.assertIn(key, self.sp._media)
		self.post_form("manage_discardDraft", {})
		self.assertNotIn(key, self.sp._media)

	def test_media_by_address_and_zope_image(self):
		from mock_media import PNG
		from mock_media import FileServer
		from Products.SocialPublisher.lib import media as media_lib
		x_mock, blossom, relay = self.media_accounts()
		files = FileServer()
		media_lib.ALLOW_PRIVATE = True
		try:
			self.sp.manage_changeProperties(dry_run=False)
			# A web address: post() accepts https:// only, the test file server is http://127.0.0.1, so the
			# entry is made the way post() makes it.
			descriptor = {"kind": "url", "url": files.url + "/photo.png", "alt": "", "filename": "photo.png",
				"content_type": "image/png"}
			entry = self.sp._new_entry("By address", None, ["main_x", "main_nostr"], media=[descriptor])
			self.sp._save(entry)
			entry = self.sp._deliver(entry["id"], ["main_x", "main_nostr"], transaction.manager, retry_temporary=False)
			self.assertEqual(entry["status"], "done")
			self.assertEqual(blossom.blobs, {})
			self.assertIn(files.url + "/photo.png", self.sp._entries[entry["id"]]["results"]["main_nostr"]["payload"]["event"]["content"])
			self.folder.manage_addImage("dot.png", PNG, "A dot")
			entry = self.sp.post("A Zope image", accounts=["main_x"], media=[{"object": self.folder["dot.png"], "alt": "Dot"}])
			self.assertEqual(entry["status"], "done")
			self.assertEqual(entry["media"][0]["kind"], "stored")
			with self.assertRaises(ValueError):
				self.sp.post("Not https", accounts=["main_x"], media=["http://example.org/a.png"])
		finally:
			media_lib.ALLOW_PRIVATE = False
			files.close()


if __name__ == "__main__":
	unittest.main()
