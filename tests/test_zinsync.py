"""Copied with Products.ZInSync between two folders. Skipped where ZInSync is not installed."""

import tempfile
import unittest

from Testing import ZopeTestCase

try:
	from Products.ZInSync import compare
	from Products.ZInSync import handlers
	from Products.ZInSync import package
	from Products.ZInSync import transfer
except ImportError:
	raise unittest.SkipTest("Products.ZInSync is not installed") from None

ZopeTestCase.installProduct("ZInSync", quiet=1)
ZopeTestCase.installProduct("SocialPublisher", quiet=1)
LIMIT = 100 << 20


class Copying(ZopeTestCase.ZopeTestCase):
	name = "social"

	def afterSetUp(self):
		self.setRoles(["Manager"])
		for side in ("one", "two"):
			self.folder.manage_addFolder(side)
		self.one, self.two = self.folder.one, self.folder.two
		self.one.manage_addProduct["SocialPublisher"].manage_addSocialPublisher(self.name, "First")

	def copy(self):
		"""Copy everything of the first folder like a server does it: (paths that arrived, what was left out)."""
		entries = [[e for e in compare.listing(side, "", True)["entries"] if e["path"]] for side in (self.one, self.two)]
		actions, skipped = transfer.build(*entries, transfer.MERGE, {}, set(self.one.objectIds()))
		actions, refused = transfer.check(self.two, actions, transfer.Rules())
		stream, self.backup = tempfile.TemporaryFile(), tempfile.TemporaryFile()
		wanted = [(a["path"], a["source"], a["action"]) for a in actions]
		try:
			transfer.pack(self.one, wanted, stream, LIMIT)
		except ValueError:
			stream = tempfile.TemporaryFile()
			transfer.pack(self.one, [w[:2] for w in wanted], stream, LIMIT)          # before 1.0.0
		self.sent = b"".join(data.read() + repr(record).encode() for record, data in package.read(stream))
		self.index = transfer.apply(self.two, actions, stream, self.backup, LIMIT)
		self.actions = actions
		return [a["action"] for a in actions], skipped + refused

	def undo(self):
		actions, skipped = transfer.check(self.two, transfer.build_restore(self.two, self.actions, self.index), transfer.Rules())
		self.assertEqual(skipped, [])
		transfer.apply(self.two, actions, self.backup, tempfile.TemporaryFile(), LIMIT, restoring=True)

	def status(self):
		found = [{e["path"]: e for e in compare.listing(side, "", True)["entries"]} for side in (self.one, self.two)]
		return compare.status_of(found[0][self.name], found[1][self.name])[0]

	def account(self, obj, aid, platform="bluesky", **values):
		obj._set_account(aid, {"platform": platform, "title": aid, "enabled": True, "default": True, "settings": {"limit": 5, "relays": ["wss://example.org"]}, **values})
		obj._set_secrets(aid, {"password": f"hidden-{aid}"})

	def test_settings_and_accounts_travel_without_keys(self):
		here = self.one.social
		self.account(here, "news")
		here._tokens["news"] = {"access": "hidden-token"}
		here.dry_run, here.timeout, here.public_address = False, 33, "https://example.org/social"
		here.post("Nobody sees this", dry_run=True)
		self.assertEqual(self.copy(), (["add"], []))
		there = self.two.social
		self.assertEqual((there.title, there.timeout, there.dry_run, there.public_address), ("First", 33, True, ""))
		self.assertEqual(there._accounts, {"news": {**here._accounts["news"], "enabled": False}})
		self.assertEqual((there._secrets, len(there._tokens), len(there._entries)), ({}, 0, 0))
		self.assertNotEqual(there._csrf_key, here._csrf_key)
		for word in (b"hidden", b"Nobody sees", here._csrf_key.encode()):
			self.assertNotIn(word, self.sent)
		self.assertEqual(self.status(), compare.SAME)

	def test_an_update_leaves_what_belongs_to_the_server(self):
		self.account(self.one.social, "news")
		self.copy()
		there = self.two.social
		there._set_account("news", {**there._accounts["news"], "enabled": True})
		there._set_secrets("news", {"password": "of this server"})
		self.account(there, "old")
		there.dry_run = False
		self.assertEqual(self.status(), compare.DIFFERENT)          # it has an account more
		self.account(self.one.social, "news", title="New title")
		self.account(self.one.social, "second")
		self.assertEqual(self.copy()[0], ["update"])
		self.assertEqual({aid: (a["title"], a["enabled"]) for aid, a in there._accounts.items()}, {"news": ("New title", True), "second": ("second", False)})
		self.assertEqual((there._secrets["news"], there.dry_run), ({"password": "of this server"}, False))
		self.assertEqual(self.status(), compare.SAME)
		self.undo()
		there = self.two.social
		self.assertEqual(sorted(there._accounts), ["news", "old"])
		self.assertEqual((there._accounts["news"]["title"], there._secrets["old"]), ("news", {"password": "hidden-old"}))

	def test_another_platform_is_switched_off(self):
		self.account(self.one.social, "news")
		self.copy()
		self.account(self.two.social, "news")
		self.account(self.one.social, "news", platform="telegram")
		self.copy()
		self.assertEqual((self.two.social._accounts["news"]["platform"], self.two.social._accounts["news"]["enabled"]), ("telegram", False))

	def test_damaged_accounts(self):
		handler = handlers.registry()["Products.SocialPublisher.publisher.SocialPublisher"]
		good = {"platform": "x", "title": "", "default": False, "settings": {}}
		for accounts in ([], {"A b": good}, {1: good}, {"a": []}, {"a": {}}, {"a": {**good, "enabled": True}}, {"a": {**good, "settings": 1}}):
			with self.assertRaisesRegex(Exception, "damaged", msg=str(accounts)):
				handler.rebuild(self.one.social, {"accounts": accounts}, None)

	def test_who_may_change_it(self):
		handler = handlers.registry()["Products.SocialPublisher.publisher.SocialPublisher"]
		self.assertEqual(handler.change_permission, "SocialPublisher: Manage accounts")


if __name__ == "__main__":
	unittest.main()
