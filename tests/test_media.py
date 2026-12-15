"""Media: fetching addresses safely, X image/GIF/video upload, Nostr links and Blossom upload. Local mocks only."""

import hashlib
import json
import unittest

from mock_media import PNG
from mock_media import Blossom
from mock_media import FileServer
from mock_x import MockX
from test_nostr import TEST_NSEC
from test_x import app
from test_x import connect
from Products.SocialPublisher.lib import media
from Products.SocialPublisher.lib.media import MediaError
from Products.SocialPublisher.lib.media import MediaSource
from Products.SocialPublisher.platforms import nostr
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError

MB = 1024 * 1024


def stored(data, content_type, filename="file", alt=""):
	return MediaSource({"content_type": content_type, "filename": filename, "alt": alt, "url": ""}, reader=lambda: [data])


class AddressTests(unittest.TestCase):
	def test_refused_addresses(self):
		for url in ("http://example.org/a.png", "https://10.0.0.1/a.png", "https://127.0.0.1/a.png",
				"https://[::1]/a.png", "https://169.254.169.254/latest", "https://localhost/a.png", "ftp://x/a.png"):
			with self.subTest(url=url):
				with self.assertRaises(MediaError):
					media.check_public_url(url)

	def test_download(self):
		server = FileServer({"/photo.png": ("image/png", PNG), "/big.png": ("image/png", b"x" * 3000)})
		media.ALLOW_PRIVATE = True
		try:
			source = MediaSource({"url": server.url + "/redirect", "alt": ""})
			source.fetch()
			self.assertEqual(source.info["content_type"], "image/png")
			self.assertEqual(source.info["size"], len(PNG))
			self.assertEqual(source.info["sha256"], hashlib.sha256(PNG).hexdigest())
			self.assertEqual(source.read_all(), PNG)
			with self.assertRaises(MediaError):
				MediaSource({"url": server.url + "/missing.png"}).fetch()
			with self.assertRaises(MediaError):
				MediaSource({"url": server.url + "/big.png"}, max_bytes=1000).fetch()
		finally:
			media.ALLOW_PRIVATE = False
			server.close()


class XMediaTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockX()
		self.x = app(self.mock)
		connect(self.mock, self.x)

	def tearDown(self):
		self.mock.close()

	def test_image_with_alt(self):
		source = stored(PNG, "image/png", "photo.png", alt="A red <dot>")
		refs = self.x.upload_media([source])
		payload = self.x.prepare("With a picture", media=refs)
		self.assertEqual(payload["body"]["media"], {"media_ids": [refs[0]["media_id"]]})
		self.assertAlmostEqual(self.x.estimate_cost(payload), 0.015 + 0.005)
		self.x.send(payload)
		item = self.mock.media[refs[0]["media_id"]]
		self.assertEqual((item["category"], item["data"], item["alt"]), ("tweet_image", PNG, "A red <dot>"))
		self.assertEqual(self.mock.posts[0]["body"]["media"]["media_ids"], [refs[0]["media_id"]])

	def test_video_in_pieces_and_processing(self):
		self.mock.processing_polls = 2
		video = b"v" * (9 * MB)
		refs = self.x.upload_media([stored(video, "video/mp4", "clip.mp4")])
		item = self.mock.media[refs[0]["media_id"]]
		self.assertEqual(item["category"], "tweet_video")
		self.assertEqual(item["segments"], [0, 1, 2])
		self.assertEqual(item["data"], video)
		self.assertEqual(item["polls"], 3)
		self.x.send(self.x.prepare("", media=refs))
		self.assertEqual(self.mock.posts[0]["body"]["text"], "")

	def test_large_gif_in_pieces(self):
		refs = self.x.upload_media([stored(b"g" * (6 * MB), "image/gif", "anim.gif")])
		self.assertEqual(self.mock.media[refs[0]["media_id"]]["category"], "tweet_gif")

	def test_rules(self):
		png = stored(PNG, "image/png")
		cases = [
			[stored(b"x", "application/pdf", "doc.pdf")],
			[png, stored(b"v", "video/mp4")],
			[png] * 5,
			[stored(b"x" * (6 * MB), "image/png")],
		]
		for sources in cases:
			for source in sources:
				source.fetch()
			with self.subTest(sources=[s.info["content_type"] for s in sources]):
				with self.assertRaises(PermanentError):
					self.x.check_media(sources)

	def test_connection_without_media_scope(self):
		"""A connection made before media support (scope without "media") must connect again."""
		self.x.tokens["scope"] = "tweet.read tweet.write users.read offline.access"
		with self.assertRaises(ConfigError) as cm:
			self.x.upload_media([stored(PNG, "image/png")])
		self.assertIn("Connect again", str(cm.exception))

	def test_dry_media_uploads_nothing(self):
		refs = self.x.dry_media([stored(PNG, "image/png", "photo.png")])
		self.assertIn("uploaded when posting", refs[0]["media_id"])
		self.assertEqual(self.mock.media, {})


class NostrMediaTests(unittest.TestCase):
	def setUp(self):
		self.blossom = Blossom()
		self.files = FileServer()
		media.ALLOW_PRIVATE = True

	def tearDown(self):
		media.ALLOW_PRIVATE = False
		self.blossom.close()
		self.files.close()

	def account(self, servers=()):
		"""servers=() means an empty list saved in the account (no default servers)."""
		return nostr.Nostr({"relays": ["wss://relay.example"], "media_servers": list(servers)}, {"nsec": TEST_NSEC})

	def test_address_linked_with_imeta(self):
		p = self.account()
		source = MediaSource({"url": self.files.url + "/photo.png", "alt": "A dot"})
		refs = p.upload_media([source])
		event = p.prepare("Look", media=refs)["event"]
		self.assertEqual(event["content"], f"Look\n{self.files.url}/photo.png")
		imeta = [t for t in event["tags"] if t[0] == "imeta"][0]
		self.assertIn(f"url {self.files.url}/photo.png", imeta)
		self.assertIn("m image/png", imeta)
		self.assertIn(f"x {hashlib.sha256(PNG).hexdigest()}", imeta)
		self.assertIn("alt A dot", imeta)
		self.assertTrue(nostr.verify_event(event))
		self.assertEqual(self.blossom.blobs, {})

	def test_upload_to_blossom(self):
		p = self.account([self.blossom.url])
		refs = p.upload_media([stored(PNG, "image/png", "photo.png")])
		sha = hashlib.sha256(PNG).hexdigest()
		self.assertEqual(refs[0]["url"], f"{self.blossom.url}/{sha}.png")
		self.assertEqual(self.blossom.blobs[sha][1], PNG)
		auth = self.blossom.auth_events[0]
		self.assertEqual(auth["pubkey"], p.prepare("x")["event"]["pubkey"])
		self.assertIn(refs[0]["url"], p.prepare("Uploaded", media=refs)["event"]["content"])

	def test_preflight_skips_refusing_server(self):
		small = Blossom(max_size=10)
		try:
			refs = self.account([small.url, self.blossom.url]).upload_media([stored(PNG, "image/png", "photo.png")])
			self.assertTrue(refs[0]["url"].startswith(self.blossom.url))
			self.assertEqual(small.methods, ["HEAD"])
			self.assertEqual(small.blobs, {})
		finally:
			small.close()

	def test_default_servers(self):
		p = nostr.Nostr({"relays": ["wss://relay.example"]}, {"nsec": TEST_NSEC})
		self.assertEqual(p._media_servers(), list(nostr.DEFAULT_MEDIA_SERVERS))
		p.check_media([stored(PNG, "image/png")])

	def test_upload_needs_a_server(self):
		with self.assertRaises(ConfigError):
			self.account().check_media([stored(PNG, "image/png")])
		with self.assertRaises(ConfigError):
			self.account(["http://media.example"]).check_media([stored(PNG, "image/png")])

	def test_server_refuses(self):
		refusing = Blossom(reject=(413, "too <b>large</b>"))
		try:
			with self.assertRaises(PermanentError) as cm:
				self.account([refusing.url]).upload_media([stored(PNG, "image/png")])
			self.assertIn("413", str(cm.exception))
		finally:
			refusing.close()

	def test_not_media(self):
		source = stored(b"%PDF", "application/pdf", "doc.pdf")
		with self.assertRaises(PermanentError):
			self.account([self.blossom.url]).check_media([source])


if __name__ == "__main__":
	unittest.main()
