"""Telegram module against the local fake Bot API (no network)."""

import unittest

from mock_media import PNG
from mock_telegram import TOKEN
from mock_telegram import MockTelegram
from Products.SocialPublisher.lib.media import MediaSource
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError
from Products.SocialPublisher.platforms.telegram import Telegram

MB = 1024 * 1024


def stored(data, content_type, filename="file"):
	return MediaSource({"content_type": content_type, "filename": filename, "url": ""}, reader=lambda: [data])


class TelegramTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockTelegram()

	def tearDown(self):
		self.mock.close()

	def bot(self, mock=None, **settings):
		mock = mock or self.mock
		return Telegram(dict({"chat_id": "@annatest", "api_base": mock.url, "link_preview": True}, **settings),
			{"bot_token": TOKEN})

	def test_validate(self):
		for settings, secrets in (({"chat_id": "@annatest"}, {"bot_token": "nonsense"}), ({"chat_id": ""}, {"bot_token": TOKEN}),
				({"chat_id": "annatest"}, {"bot_token": TOKEN}), ({"chat_id": "@x", "api_base": "http://example.org"}, {"bot_token": TOKEN})):
			with self.subTest(settings=settings):
				with self.assertRaises(ConfigError):
					Telegram(settings, secrets).validate()
		Telegram({"chat_id": "-1001234567890"}, {"bot_token": TOKEN}).validate()

	def test_text_with_link(self):
		p = self.bot()
		result = p.send(p.prepare("Hello Telegram", "https://example.org/"))
		method, fields, files = self.mock.calls[-1]
		self.assertEqual(method, "sendMessage")
		self.assertEqual(fields["text"], "Hello Telegram\nhttps://example.org/")
		self.assertEqual(fields["link_preview_options"], {"is_disabled": False})
		self.assertEqual(result["url"], f"https://t.me/annatest/{result['remote_id']}")

	def test_limits(self):
		p = self.bot()
		self.assertEqual(p.check("a" * 4096)["ok"], True)
		self.assertEqual(p.check("a" * 4097)["ok"], False)
		with self.assertRaises(PermanentError):
			p.prepare("a" * 5000)

	def test_one_photo_with_caption(self):
		p = self.bot(silent=True)
		source = stored(PNG, "image/png", "dot.png")
		refs = p.upload_media([source])
		p.send(p.prepare("A dot", media=refs), media=[stored(PNG, "image/png", "dot.png")])
		method, fields, files = self.mock.calls[-1]
		self.assertEqual(method, "sendPhoto")
		self.assertEqual(fields["caption"], "A dot")
		self.assertEqual(fields["disable_notification"], True)
		self.assertEqual(files["photo"], ("dot.png", "image/png", PNG))

	def test_group_and_long_text(self):
		p = self.bot()
		media = [stored(PNG, "image/png", "a.png"), stored(b"v" * 2000, "video/mp4", "b.mp4")]
		long_text = "x" * 2000
		result = p.send(p.prepare(long_text, media=p.upload_media(media)), media=media)
		methods = [c[0] for c in self.mock.posts]
		self.assertEqual(methods, ["sendMediaGroup", "sendMessage"])
		group = self.mock.posts[0]
		self.assertEqual([m["type"] for m in group[1]["media"]], ["photo", "video"])
		self.assertNotIn("caption", group[1]["media"][0])
		self.assertEqual(self.mock.posts[1][1]["text"], long_text)
		self.assertEqual(result["details"]["messages"], 3)

	def test_text_after_media_fails(self):
		mock = MockTelegram(mode="fail_text")
		try:
			p = self.bot(mock)
			media = [stored(PNG, "image/png")]
			with self.assertRaises(UnknownOutcomeError):
				p.send(p.prepare("y" * 1500, media=p.upload_media(media)), media=media)
		finally:
			mock.close()

	def test_media_rules(self):
		p = self.bot()
		cases = [
			[stored(b"%PDF", "application/pdf", "a.pdf")],
			[stored(b"x" * (11 * MB), "image/png")],
			[stored(PNG, "image/png")] * 11,
			[stored(PNG, "image/gif"), stored(PNG, "image/png")],
		]
		for sources in cases:
			for s in sources:
				s.fetch()
			with self.subTest(n=len(sources)):
				with self.assertRaises(PermanentError):
					p.check_media(sources)

	def test_errors(self):
		for mode, error in (("flood", TemporaryError), ("drop", UnknownOutcomeError)):
			mock = MockTelegram(mode=mode)
			try:
				with self.subTest(mode=mode):
					p = self.bot(mock)
					with self.assertRaises(error):
						p.send(p.prepare("x"))
			finally:
				mock.close()
		bad = Telegram({"chat_id": "@annatest", "api_base": self.mock.url}, {"bot_token": "999:wrong"})
		with self.assertRaises(ConfigError):
			bad.send(bad.prepare("x"))

	def test_connection(self):
		self.assertEqual(self.bot().test_connection(), {"ok": True, "message": "bot @anna_test_bot can post to Test <b>channel</b>"})
		mock = MockTelegram(mode="not_admin")
		try:
			result = self.bot(mock).test_connection()
			self.assertFalse(result["ok"])
			self.assertIn("administrator", result["message"])
		finally:
			mock.close()
		other = self.bot(chat_id="@otherchan")
		self.assertFalse(other.test_connection()["ok"])


if __name__ == "__main__":
	unittest.main()
