"""X module: OAuth 2.0 with PKCE, weighted length and sending, against a local mock API only."""

import time
import unittest
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from mock_x import CLIENT
from mock_x import MockX
from Products.SocialPublisher.lib import textlen
from Products.SocialPublisher.platforms import x
from Products.SocialPublisher.platforms.base import BudgetError
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError

CALLBACK = "https://site.example/social_publisher/oauth_callback"


class LengthTests(unittest.TestCase):
	def test_weights(self):
		cases = {
			"a" * 280: 280,
			"ação é": 6,
			"日本": 4,
			"\U0001F600": 2,
			"\U0001F44D\U0001F3FD": 2,
			"\U0001F468‍\U0001F469‍\U0001F467": 2,
			"\U0001F1F5\U0001F1F9": 2,
			"see https://example.org/a/very/long/path/that/is/longer/than/23": 4 + 23,
			"www.example.org/page.": 23 + 1,
		}
		for text, expected in cases.items():
			with self.subTest(text=text):
				self.assertEqual(textlen.weighted_length(text), expected)


def app(mock, tokens=None, secret=None):
	settings = {"client_id": CLIENT["client_id"], "api_base": mock.url, "authorize_url": mock.authorize_url}
	return x.X(settings, {"client_secret": secret or CLIENT["client_secret"]}, timeout=3, tokens=tokens)


def connect(mock, p):
	"""The whole browser round trip: start, X's page, callback, code exchange."""
	url, private = p.start_authorization(CALLBACK, "state-123")
	back = parse_qs(urlsplit(mock.authorize(url)).query)
	assert back["state"] == ["state-123"]
	return p.finish_authorization(back["code"][0], CALLBACK, private)


class AuthorizationTests(unittest.TestCase):
	def setUp(self):
		self.mock = MockX()

	def test_every_permission_required_at_connect(self):
		mock = MockX(scope="tweet.read tweet.write users.read offline.access")
		try:
			x = app(mock)
			with self.assertRaises(ConfigError) as cm:
				connect(mock, x)
			self.assertIn("media", str(cm.exception))
		finally:
			mock.close()

	def tearDown(self):
		self.mock.close()

	def test_authorize_url(self):
		url, private = app(self.mock).start_authorization(CALLBACK, "s")
		query = parse_qs(urlsplit(url).query)
		self.assertEqual(query["redirect_uri"], [CALLBACK])
		self.assertEqual(query["scope"], ["tweet.read tweet.write users.read offline.access media"])
		self.assertIn("%20", url)
		self.assertTrue(43 <= len(private["code_verifier"]) <= 128)
		self.assertNotIn(private["code_verifier"], url)

	def test_connect_refresh_revoke(self):
		p = app(self.mock)
		with self.assertRaises(ConfigError):
			p.validate()
		tokens = connect(self.mock, p)
		self.assertEqual(tokens["username"], "testaccount")
		self.assertEqual(p.connection_status()[:22], "connected as @testacco")
		self.assertFalse(p.needs_refresh())
		p.tokens["expires_ts"] = time.time() + 60
		self.assertTrue(p.needs_refresh())
		old_refresh = p.tokens["refresh_token"]
		new = p.refresh_tokens()
		self.assertNotEqual(new["refresh_token"], old_refresh)
		self.assertEqual(new["username"], "testaccount")
		stale = app(self.mock, tokens=dict(new, refresh_token=old_refresh))
		with self.assertRaises(ConfigError):
			stale.refresh_tokens()
		self.assertTrue(p.test_connection()["ok"])
		p.revoke_tokens()
		self.assertIn(new["refresh_token"], self.mock.revoked)
		self.assertFalse(p.test_connection()["ok"])

	def test_code_single_use_and_pkce(self):
		p = app(self.mock)
		url, private = p.start_authorization(CALLBACK, "s")
		code = parse_qs(urlsplit(self.mock.authorize(url)).query)["code"][0]
		with self.assertRaises(ConfigError):
			p.finish_authorization(code, CALLBACK, {"code_verifier": "wrong" * 10})
		url, private = p.start_authorization(CALLBACK, "s")
		code = parse_qs(urlsplit(self.mock.authorize(url)).query)["code"][0]
		p.finish_authorization(code, CALLBACK, private)
		with self.assertRaises(ConfigError):
			p.finish_authorization(code, CALLBACK, private)

	def test_wrong_client_secret(self):
		p = app(self.mock, secret="wrong")
		url, private = p.start_authorization(CALLBACK, "s")
		code = parse_qs(urlsplit(self.mock.authorize(url)).query)["code"][0]
		with self.assertRaises(ConfigError) as cm:
			p.finish_authorization(code, CALLBACK, private)
		self.assertNotIn("wrong", str(cm.exception))

	def test_scope_without_posting(self):
		mock = MockX(scope="tweet.read users.read offline.access")
		try:
			with self.assertRaises(ConfigError):
				connect(mock, app(mock))
		finally:
			mock.close()


class SendTests(unittest.TestCase):
	def setUp(self):
		self.mocks = []

	def tearDown(self):
		for mock in self.mocks:
			mock.close()

	def connected(self, mode="ok", **kw):
		mock = MockX(mode, **kw)
		self.mocks.append(mock)
		p = app(mock)
		connect(mock, p)
		mock.mode = mode
		return mock, p

	def test_post(self):
		mock, p = self.connected()
		payload = p.prepare("Hello X", "https://example.org/")
		self.assertEqual(payload["body"], {"text": "Hello X\nhttps://example.org/"})
		result = p.send(payload)
		self.assertEqual(result["remote_id"], "1800000000000000001")
		self.assertEqual(result["url"], "https://x.com/testaccount/status/1800000000000000001")
		self.assertEqual(mock.posts[0]["body"], payload["body"])

	def test_cost(self):
		mock, p = self.connected()
		self.assertEqual(p.estimate_cost(p.prepare("No link")), 0.015)
		self.assertEqual(p.estimate_cost(p.prepare("Link", "https://example.org")), 0.20)

	def test_too_long(self):
		mock, p = self.connected()
		with self.assertRaises(PermanentError):
			p.prepare("a" * 281)
		self.assertFalse(p.check("a" * 270, "https://example.org")["ok"])

	def test_errors(self):
		cases = {
			"unauthorized": PermanentError,
			"no_credits": BudgetError,
			"duplicate": PermanentError,
			"rate_limited": TemporaryError,
			"server_error": TemporaryError,
			"drop": UnknownOutcomeError,
			"no_id": UnknownOutcomeError,
		}
		for mode, error in cases.items():
			with self.subTest(mode=mode):
				mock, p = self.connected()
				payload = p.prepare(f"Hello {mode}")
				mock.mode = mode
				with self.assertRaises(error) as cm:
					p.send(payload)
				if mode == "rate_limited":
					self.assertEqual(cm.exception.details["rate_limit_reset"], "1800000000")
				if mode == "unauthorized":
					self.assertIn("<b>bad</b>", str(cm.exception))

	def test_unreachable_is_temporary(self):
		mock, p = self.connected()
		payload = p.prepare("Hello")
		mock.close()
		self.mocks.remove(mock)
		with self.assertRaises(TemporaryError):
			p.send(payload)

	def test_connection_other_user(self):
		mock, p = self.connected()
		mock.username = "someoneelse"
		result = p.test_connection()
		self.assertFalse(result["ok"])
		self.assertIn("@someoneelse", result["message"])

	def test_config(self):
		base = {"client_id": "id", "api_base": "https://api.x.com"}
		for settings in ({"api_base": "http://api.example"}, {"authorize_url": "http://x.example/auth"}, {"client_id": ""}):
			with self.subTest(settings=settings):
				with self.assertRaises(ConfigError):
					x.X(dict(base, **settings), {"client_secret": "s"}, tokens={"access_token": "a"}).validate()
		with self.assertRaises(ConfigError):
			x.X(base, {}, tokens={"access_token": "a"}).validate()


if __name__ == "__main__":
	unittest.main()
