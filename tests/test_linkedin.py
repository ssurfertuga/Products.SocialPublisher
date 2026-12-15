"""LinkedIn module against the local fake (no network)."""

import time
import unittest
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from mock_linkedin import CLIENT
from mock_linkedin import MockLinkedIn
from mock_media import PNG
from Products.SocialPublisher.lib.media import MediaSource
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError
from Products.SocialPublisher.platforms.linkedin import LinkedIn
from Products.SocialPublisher.platforms.linkedin import little

REDIRECT = "https://example.org/social_publisher/oauth_callback"


def app(mock, tokens=None):
	return LinkedIn({"client_id": CLIENT[0], "api_base": mock.url, "auth_base": mock.url}, {"client_secret": CLIENT[1]},
		tokens=tokens)


def connect(mock, p):
	url, private = p.start_authorization(REDIRECT, "state123")
	back = mock.authorize(url)
	code = parse_qs(urlsplit(back).query)["code"][0]
	p.tokens = p.finish_authorization(code, REDIRECT, private)
	return p.tokens


def stored(data, content_type, filename="file", alt=""):
	return MediaSource({"content_type": content_type, "filename": filename, "alt": alt, "url": ""}, reader=lambda: [data])


class LinkedInTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockLinkedIn()
		self.li = app(self.mock)

	def tearDown(self):
		self.mock.close()

	def test_little_escaping(self):
		self.assertEqual(little("Hi (all) #zope @me a_b *x* #"), "Hi \\(all\\) #zope \\@me a\\_b \\*x\\* \\#")
		self.assertEqual(little("[x]{y}<z>|~\\"), "\\[x\\]\\{y\\}\\<z\\>\\|\\~\\\\")

	def test_connect_and_post(self):
		with self.assertRaises(ConfigError):
			self.li.validate()
		tokens = connect(self.mock, self.li)
		self.assertEqual(tokens["sub"], "782bbtaQ")
		self.assertAlmostEqual(tokens["expires_ts"], time.time() + 5184000, delta=5)
		self.assertIn("connected as Anna <Test> until", self.li.connection_status())
		payload = self.li.prepare("New article (with notes)", "https://example.org/a")
		result = self.li.send(payload)
		post = self.mock.posts[0]
		self.assertEqual(post["author"], "urn:li:person:782bbtaQ")
		self.assertEqual(post["commentary"], "New article \\(with notes\\)\nhttps://example.org/a")
		self.assertEqual((post["visibility"], post["lifecycleState"]), ("PUBLIC", "PUBLISHED"))
		self.assertEqual(self.mock.versions, {"202611"})
		self.assertEqual(result["url"], f"https://www.linkedin.com/feed/update/{result['remote_id']}/")
		self.assertTrue(self.li.test_connection()["ok"])
		self.li.revoke_tokens()
		self.assertEqual(self.mock.revoked, [tokens["access_token"]])

	def test_expired_connection(self):
		mock = MockLinkedIn(expires_in=1)
		try:
			p = app(mock)
			connect(mock, p)
			time.sleep(1.1)
			with self.assertRaises(ConfigError) as cm:
				p.validate()
			self.assertIn("Connect again", str(cm.exception))
			self.assertIn("expired", p.connection_status())
		finally:
			mock.close()

	def test_missing_permission(self):
		mock = MockLinkedIn(mode="no_share")
		try:
			with self.assertRaises(ConfigError) as cm:
				connect(mock, app(mock))
			self.assertIn("w_member_social", str(cm.exception))
		finally:
			mock.close()

	def test_images(self):
		connect(self.mock, self.li)
		sources = [stored(PNG, "image/png", "a.png", alt="First"), stored(PNG + b"2", "image/png", "b.png")]
		refs = self.li.upload_media(sources)
		self.assertEqual(sorted(self.mock.uploads.values()), sorted([PNG, PNG + b"2"]))
		self.li.send(self.li.prepare("Two pictures", media=refs))
		images = self.mock.posts[0]["content"]["multiImage"]["images"]
		self.assertEqual(images[0], {"id": refs[0]["id"], "altText": "First"})
		self.assertEqual(images[1], {"id": refs[1]["id"]})
		one = self.li.prepare("One", media=refs[:1])["body"]["content"]
		self.assertEqual(one, {"media": {"id": refs[0]["id"], "altText": "First"}})

	def test_video_in_parts(self):
		connect(self.mock, self.li)
		video = b"v" * (9 * 1024 * 1024)
		refs = self.li.upload_media([stored(video, "video/mp4", "clip.mp4")])
		self.assertEqual(b"".join(v for k, v in sorted(self.mock.uploads.items())), video)
		self.assertEqual(self.mock.videos[refs[0]["id"]]["status"], "AVAILABLE")
		content = self.li.prepare("", media=refs)["body"]["content"]
		self.assertEqual(content["media"]["id"], refs[0]["id"])
		self.assertEqual(content["media"]["title"], "clip.mp4")

	def test_rules_and_errors(self):
		connect(self.mock, self.li)
		for sources in ([stored(b"x", "video/quicktime")], [stored(PNG, "image/png"), stored(b"v", "video/mp4")],
				[stored(PNG, "image/png")] * 21, [stored(b"x", "application/pdf")]):
			for s in sources:
				s.fetch()
			with self.subTest(kinds=[s.info["content_type"] for s in sources]):
				with self.assertRaises(PermanentError):
					self.li.check_media(sources)
		with self.assertRaises(PermanentError):
			self.li.prepare("x" * 3001)
		for mode, error in (("old_version", ConfigError), ("drop", UnknownOutcomeError)):
			mock = MockLinkedIn(mode=mode)
			try:
				p = app(mock)
				connect(mock, p)
				with self.subTest(mode=mode):
					with self.assertRaises(error):
						p.send(p.prepare("x"))
			finally:
				mock.close()


if __name__ == "__main__":
	unittest.main()
