"""Facebook Page and Instagram modules against the local fake Graph API (no network)."""

import unittest
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from mock_media import PNG
from mock_meta import APP
from mock_meta import MockMeta
from Products.SocialPublisher.lib.media import MediaSource
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError
from Products.SocialPublisher.platforms.meta import Facebook
from Products.SocialPublisher.platforms.meta import Instagram

REDIRECT = "https://example.org/social_publisher/oauth_callback"
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 100


def make(cls, mock, **settings):
	p = cls(dict({"app_id": APP[0], "graph_base": mock.url, "dialog_base": mock.url}, **settings), {"app_secret": APP[1]})
	p.poll_seconds = 0.01
	return p


def connect(mock, p):
	url, private = p.start_authorization(REDIRECT, "st")
	back = mock.authorize(url)
	p.tokens = p.finish_authorization(parse_qs(urlsplit(back).query)["code"][0], REDIRECT, private)
	return p.tokens


def stored(data, content_type, filename="file", public_url="", alt=""):
	return MediaSource({"content_type": content_type, "filename": filename, "url": "", "alt": alt,
		"public_url": public_url}, reader=lambda: [data])


class FacebookTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockMeta()
		self.fb = make(Facebook, self.mock)

	def tearDown(self):
		self.mock.close()

	def test_connect_and_text(self):
		with self.assertRaises(ConfigError):
			self.fb.validate()
		tokens = connect(self.mock, self.fb)
		self.assertEqual([p["name"] for p in tokens["pages"]], ["Anna <Page>"])
		self.assertTrue(tokens["user_token"].startswith("long-"))
		self.assertEqual(self.fb.connection_status(), "connected as Anna Test, Page Anna <Page>")
		result = self.fb.send(self.fb.prepare("Hello Page", "https://example.org/"))
		self.assertEqual(self.mock.feed[0], {"message": "Hello Page", "link": "https://example.org/"})
		self.assertEqual(result["url"], f"https://www.facebook.com/{result['remote_id']}")
		self.assertTrue(self.fb.test_connection()["ok"])
		self.fb.revoke_tokens()
		self.assertEqual(self.mock.revoked, 1)

	def test_photos(self):
		connect(self.mock, self.fb)
		one = [stored(PNG, "image/png", "a.png")]
		self.fb.send(self.fb.prepare("One photo", media=self.fb.upload_media(one)), media=one)
		self.assertEqual(self.mock.photos[0][0]["caption"], "One photo")
		self.assertEqual(self.mock.photos[0][1]["source"][2], PNG)
		two = [stored(PNG, "image/png", "a.png"), stored(JPEG, "image/jpeg", "b.jpg")]
		self.fb.send(self.fb.prepare("Two", media=self.fb.upload_media(two)), media=two)
		self.assertEqual([f.get("published") for f, _ in self.mock.photos[1:]], ["false", "false"])
		post = self.mock.feed[-1]
		self.assertEqual(post["message"], "Two")
		self.assertEqual(post["attached_media[1]"], '{"media_fbid": "photo3"}')

	def test_page_choice_and_scopes(self):
		mock = MockMeta(pages=(("1", "First", None), ("2", "Second", None)))
		try:
			p = make(Facebook, mock)
			connect(mock, p)
			with self.assertRaises(ConfigError) as cm:
				p.validate()
			self.assertIn("First, Second", str(cm.exception))
			p.settings["page"] = "Second"
			p.send(p.prepare("to second"))
			self.assertEqual(len(mock.feed), 1)
			p.settings["page"] = "Third"
			with self.assertRaises(ConfigError):
				p.validate()
		finally:
			mock.close()
		mock = MockMeta(deny={"pages_manage_posts"})
		try:
			with self.assertRaises(ConfigError) as cm:
				connect(mock, make(Facebook, mock))
			self.assertIn("pages_manage_posts", str(cm.exception))
		finally:
			mock.close()

	def test_login_configuration(self):
		p = make(Facebook, self.mock, config_id="777")
		url, _ = p.start_authorization(REDIRECT, "st")
		query = parse_qs(urlsplit(url).query)
		self.assertEqual(query["config_id"], ["777"])
		self.assertNotIn("scope", query)
		connect(self.mock, p)
		p.send(p.prepare("via configuration"))
		self.assertEqual(self.mock.feed[-1]["message"], "via configuration")
		short_config = make(Facebook, self.mock, config_id="778")
		with self.assertRaises(ConfigError) as cm:
			connect(self.mock, short_config)
		self.assertIn("login configuration", str(cm.exception))
		with self.assertRaises(ConfigError):
			make(Facebook, self.mock, config_id="abc").start_authorization(REDIRECT, "st")

	def test_errors(self):
		mock = MockMeta(mode="drop")
		try:
			p = make(Facebook, mock)
			connect(mock, p)
			with self.assertRaises(UnknownOutcomeError):
				p.send(p.prepare("x"))
			mock.mode = "expired"
			with self.assertRaises(ConfigError):
				p.send(p.prepare("x"))
		finally:
			mock.close()


def web(data, content_type, filename, url="", alt=""):
	"""A source as the core builds it: url = its web address ("" for an uploaded file)."""
	return MediaSource({"content_type": content_type, "filename": filename, "url": url, "alt": alt}, reader=lambda: [data])


class InstagramTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockMeta()
		self.ig = make(Instagram, self.mock)
		self.served = []
		self.ig.public_base = "https://example.org/sp"
		self.ig.public_file = self.serve

	def serve(self, data, content_type):
		data = data if isinstance(data, bytes) else data.read()
		self.served.append((content_type, data))
		return f"https://example.org/sp/media_file?k={len(self.served)}"

	def tearDown(self):
		self.mock.close()

	def test_one_image(self):
		connect(self.mock, self.ig)
		self.assertEqual(self.ig.identify(), "@anna_test")
		self.assertEqual(self.ig.profile_url(), "https://www.instagram.com/anna_test/")
		self.assertEqual(self.ig.test_connection()["message"],
			"connected as Anna Test, Page Anna <Page>; posts to Instagram @anna_test")
		media = [web(JPEG, "image/jpeg", "a.jpg", "https://example.org/a.jpg", alt="A cat")]
		refs = self.ig.upload_media(media)
		result = self.ig.send(self.ig.prepare("Caption #zope", "https://example.org/", media=refs), media=media)
		self.assertEqual(self.mock.published[0], {"image_url": "https://example.org/a.jpg",
			"caption": "Caption #zope\nhttps://example.org/", "alt_text": "A cat"})
		self.assertEqual(result["url"], "https://www.instagram.com/p/1/")
		self.assertEqual(self.served, [])

	def test_uploaded_and_converted(self):
		from PIL import Image
		import io
		connect(self.mock, self.ig)
		buffer = io.BytesIO()
		Image.new("RGBA", (40, 20), (200, 30, 30, 128)).save(buffer, "PNG")
		png = buffer.getvalue()
		media = [web(JPEG, "image/jpeg", "up.jpg"), web(png, "image/png", "up.png"),
			web(png, "image/png", "site.png", "https://example.org/site.png")]
		self.ig.send(self.ig.prepare("Three", media=self.ig.upload_media(media)), media=media)
		self.assertEqual(self.served[0], ("image/jpeg", JPEG))
		for content_type, data in self.served[1:]:
			self.assertEqual(content_type, "image/jpeg")
			with Image.open(io.BytesIO(data)) as image:
				self.assertEqual((image.format, image.mode, image.size), ("JPEG", "RGB", (40, 21)))
		children = [self.mock.containers[c]["fields"]["image_url"] for c in self.mock.published[0]["children"].split(",")]
		self.assertEqual(children, [f"https://example.org/sp/media_file?k={n}" for n in (1, 2, 3)])

	def test_shape_padded(self):
		"""Images outside 4:5 to 1.91:1 (Instagram error 36003) are padded, never cropped; fitting JPEGs stay direct."""
		from PIL import Image
		import io
		connect(self.mock, self.ig)

		def jpeg(size, colour=(20, 30, 40)):
			buffer = io.BytesIO()
			Image.new("RGB", size, colour).save(buffer, "JPEG")
			return buffer.getvalue()
		wide = web(jpeg((300, 100)), "image/jpeg", "wide.jpg", "https://example.org/wide.jpg")
		tall = web(jpeg((100, 300)), "image/jpeg", "tall.jpg")
		square = web(jpeg((100, 100)), "image/jpeg", "square.jpg", "https://example.org/square.jpg")
		media = [wide, tall, square]
		self.ig.check_media(media)
		self.ig.send(self.ig.prepare("Shapes", media=self.ig.upload_media(media)), media=media)
		children = [self.mock.containers[c]["fields"]["image_url"] for c in self.mock.published[0]["children"].split(",")]
		self.assertEqual(children[2], "https://example.org/square.jpg")
		self.assertEqual(len(self.served), 2)
		sizes = []
		for content_type, data in self.served:
			with Image.open(io.BytesIO(data)) as image:
				sizes.append(image.size)
				corner = image.getpixel((0, 0))
			self.assertTrue(all(abs(a - b) < 8 for a, b in zip(corner, (20, 30, 40))), corner)
		self.assertEqual(sizes, [(300, 158), (240, 300)])
		for width, height in sizes:
			self.assertTrue(0.8 - 0.005 <= width / height <= 1.91 + 0.005)
		self.ig.public_base = ""
		with self.assertRaises(PermanentError) as cm:
			self.ig.check_media([web(jpeg((300, 100)), "image/jpeg", "wide.jpg", "https://example.org/wide.jpg")])
		self.assertIn("padded", str(cm.exception))

	def test_carousel_and_reel(self):
		connect(self.mock, self.ig)
		media = [web(JPEG, "image/jpeg", "a.jpg", "https://example.org/a.jpg"),
			web(b"v" * 50, "video/mp4", "b.mp4", "https://example.org/b.mp4")]
		self.ig.send(self.ig.prepare("Two", media=self.ig.upload_media(media)), media=media)
		parent = self.mock.published[0]
		self.assertEqual((parent["media_type"], parent["caption"]), ("CAROUSEL", "Two"))
		children = [self.mock.containers[c]["fields"] for c in parent["children"].split(",")]
		self.assertEqual(children[1], {"is_carousel_item": "true", "media_type": "VIDEO", "video_url": "https://example.org/b.mp4"})
		reel = [web(b"v" * 50, "video/mp4", "r.mp4")]
		self.ig.send(self.ig.prepare("", media=self.ig.upload_media(reel)), media=reel)
		self.assertEqual(self.mock.published[1]["media_type"], "REELS")
		self.assertEqual(self.served[-1], ("video/mp4", b"v" * 50))

	def test_rules(self):
		connect(self.mock, self.ig)
		with self.assertRaises(PermanentError):
			self.ig.prepare("text only")
		with self.assertRaises(PermanentError):
			self.ig.check_media([web(JPEG, "image/jpeg", "a.jpg", "https://example.org/a.jpg")] * 11)
		with self.assertRaises(PermanentError):
			self.ig.check_media([web(b"v", "video/webm", "a.webm", "https://example.org/a.webm")])
		self.ig.public_base = ""
		self.ig.check_media([web(JPEG, "image/jpeg", "a.jpg", "https://example.org/a.jpg")])
		for source in (web(JPEG, "image/jpeg", "up.jpg"), web(PNG, "image/png", "a.png", "https://example.org/a.png")):
			with self.subTest(name=source.info["filename"]):
				with self.assertRaises(PermanentError) as cm:
					self.ig.check_media([source])
				self.assertIn("public https", str(cm.exception))

	def test_page_without_instagram(self):
		mock = MockMeta(pages=(("1", "Plain", None),))
		try:
			p = make(Instagram, mock)
			connect(mock, p)
			with self.assertRaises(ConfigError) as cm:
				p.validate()
			self.assertIn("Linked accounts", str(cm.exception))
		finally:
			mock.close()


if __name__ == "__main__":
	unittest.main()
