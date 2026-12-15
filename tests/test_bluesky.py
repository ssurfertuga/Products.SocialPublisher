"""Bluesky module against the local fake PDS (no network)."""

import unittest

from mock_bluesky import APP_PASSWORD
from mock_bluesky import HANDLE
from mock_bluesky import MockBluesky
from mock_media import PNG
from Products.SocialPublisher.lib import media as media_lib
from Products.SocialPublisher.lib.media import MediaSource
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError
from Products.SocialPublisher.platforms.bluesky import Bluesky
from Products.SocialPublisher.platforms.bluesky import graphemes


def make(mock, password=APP_PASSWORD, **settings):
	return Bluesky(dict({"handle": "@" + HANDLE, "service": mock.url}, **settings), {"app_password": password})


def stored(data, content_type, filename="file", alt=""):
	return MediaSource({"content_type": content_type, "filename": filename, "alt": alt, "url": ""}, reader=lambda: [data])


class BlueskyTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockBluesky()

	def tearDown(self):
		self.mock.close()
		media_lib.ALLOW_PRIVATE = False

	def test_graphemes(self):
		self.assertEqual(graphemes("abc"), 3)
		self.assertEqual(graphemes("é"), 1)
		self.assertEqual(graphemes("👍🏽"), 1)
		self.assertEqual(graphemes("👨‍👩‍👧"), 1)
		self.assertEqual(graphemes("🇵🇹🇪🇺"), 2)
		self.assertEqual(graphemes("❤️ ok"), 4)
		self.assertEqual(graphemes("a\r\nb"), 3)

	def test_validate(self):
		with self.assertRaises(ConfigError) as cm:
			make(self.mock, password="my real password").validate()
		self.assertIn("app password", str(cm.exception))
		with self.assertRaises(ConfigError):
			Bluesky({"handle": "not a handle"}, {"app_password": APP_PASSWORD}).validate()
		with self.assertRaises(ConfigError):
			make(self.mock, password="zzzz-zzzz-zzzz-zzzz").test_connection()
		self.assertEqual(make(self.mock).test_connection()["message"], f"logged in as @{HANDLE} (user@example.org)")

	def test_limits(self):
		p = make(self.mock)
		self.assertTrue(p.check("👍🏽" * 300)["ok"])
		self.assertEqual(p.check("👍🏽" * 300)["length"], 300)
		self.assertFalse(p.check("a" * 301)["ok"])
		with self.assertRaises(PermanentError):
			p.prepare("x" * 301)

	def test_post_with_facets(self):
		p = make(self.mock, language="pt, en")
		text = "Olá (ver https://example.org/a?b=1). #Zope #2026 @friend.bsky.social @nobody.example.org"
		result = p.send(p.prepare(text))
		record = self.mock.records[0]
		self.assertEqual(record["text"], text)
		self.assertEqual(record["langs"], ["pt", "en"])
		self.assertTrue(record["createdAt"].endswith("Z"))
		data = text.encode("utf-8")
		found = [(data[f["index"]["byteStart"]:f["index"]["byteEnd"]].decode(), f["features"][0]) for f in record["facets"]]
		self.assertEqual(found, [
			("https://example.org/a?b=1", {"$type": "app.bsky.richtext.facet#link", "uri": "https://example.org/a?b=1"}),
			("#Zope", {"$type": "app.bsky.richtext.facet#tag", "tag": "Zope"}),
			("@friend.bsky.social", {"$type": "app.bsky.richtext.facet#mention", "did": "did:plc:friend456"}),
		])
		self.assertEqual(result["url"], f"https://bsky.app/profile/{HANDLE}/post/3lrec1")
		self.assertEqual(result["remote_id"], "at://did:plc:testanna123/app.bsky.feed.post/3lrec1")

	def test_images(self):
		p = make(self.mock)
		sources = [stored(PNG, "image/png", "a.png", alt="A dot"), stored(b"\xff\xd8\xff" + b"j" * 100, "image/jpeg", "b.jpg")]
		refs = p.upload_media(sources)
		p.send(p.prepare("Two images https://example.org/", media=refs))
		embed = self.mock.records[0]["embed"]
		self.assertEqual(embed["$type"], "app.bsky.embed.images")
		self.assertEqual([i["alt"] for i in embed["images"]], ["A dot", ""])
		self.assertEqual(self.mock.sessions, 1)
		for sources in ([stored(PNG, "image/png")] * 5, [stored(b"v", "video/mp4")], [stored(b"x" * 1000001, "image/png")]):
			for s in sources:
				s.fetch()
			with self.subTest(n=len(sources)):
				with self.assertRaises(PermanentError):
					p.check_media(sources)

	def test_link_card(self):
		media_lib.ALLOW_PRIVATE = True
		mock = MockBluesky(page='<html><head><title>Fallback</title><meta property="og:title" content="Anna &amp; Zope">'
			'<meta property="og:description" content="About things"><meta property="og:image" content="/og.png"></head></html>')
		mock.page_image = ("image/png", PNG)
		try:
			p = make(mock)
			p.send(p.prepare("Read this", f"{mock.url}/page"))
			card = mock.records[0]["embed"]
			self.assertEqual(card["$type"], "app.bsky.embed.external")
			self.assertEqual(card["external"]["title"], "Anna & Zope")
			self.assertEqual(card["external"]["description"], "About things")
			self.assertIn(card["external"]["thumb"]["ref"]["$link"], mock.blobs)
			off = make(mock, link_card=False)
			off.send(off.prepare("No card", f"{mock.url}/page"))
			self.assertNotIn("embed", mock.records[1])
			missing = make(mock)
			missing.send(missing.prepare("Broken page", f"{mock.url}/nothing"))
			self.assertNotIn("embed", mock.records[2])
		finally:
			mock.close()

	def test_errors(self):
		for mode, error in (("rate", TemporaryError), ("drop", UnknownOutcomeError)):
			mock = MockBluesky(mode=mode)
			try:
				with self.subTest(mode=mode):
					p = make(mock)
					with self.assertRaises(error) as cm:
						p.send(p.prepare("x"))
					if mode == "rate":
						self.assertIn("retry_after", cm.exception.details)
			finally:
				mock.close()


if __name__ == "__main__":
	unittest.main()
