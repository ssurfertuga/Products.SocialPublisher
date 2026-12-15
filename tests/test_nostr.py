"""Nostr module: NIP-19 encodings, events, sending and relay-list import, against local mock relays only."""

import time
import unittest

from mock_relay import MockRelay
from Products.SocialPublisher.lib import bech32
from Products.SocialPublisher.lib import bip340
from Products.SocialPublisher.platforms import nostr
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import TemporaryError

# Examples from NIP-19
NIP19_NPUB = "npub10elfcs4fr0l0r8af98jlmgdh9c8tcxjvz9qkw038js35mp4dma8qzvjptg"
NIP19_NPUB_HEX = "7e7e9c42a91bfef19fa929e5fda1b72e0ebc1a4c1141673e2794234d86addf4e"
NIP19_NSEC = "nsec1vl029mgpspedva04g90vltkh6fvh240zqtv9k0t9af8935ke9laqsnlfe5"
NIP19_NSEC_HEX = "67dea2ed018072d675f5415ecfaed7d2597555e202d85b3d65ea4e58d2d92ffa"

# A throwaway test key (BIP-340 test vector 1); never used outside tests
TEST_SECKEY = bytes.fromhex("B7E151628AED2A6ABF7158809CF4F3C762E7160F38B4DA56A784D9045190CFEF")
TEST_NSEC = bech32.encode("nsec", TEST_SECKEY)


def platform(relays, min_ok=2, **settings):
	return nostr.Nostr({"relays": relays, "min_ok": min_ok, **settings}, {"nsec": TEST_NSEC}, timeout=2)


class Bech32Tests(unittest.TestCase):
	def test_nip19_examples(self):
		self.assertEqual(bech32.decode_key(NIP19_NPUB, "npub").hex(), NIP19_NPUB_HEX)
		self.assertEqual(bech32.decode_key(NIP19_NSEC, "nsec").hex(), NIP19_NSEC_HEX)
		self.assertEqual(bech32.npub(bytes.fromhex(NIP19_NPUB_HEX)), NIP19_NPUB)

	def test_wrong_kind_and_checksum(self):
		with self.assertRaises(bech32.Bech32Error):
			bech32.decode_key(NIP19_NPUB, "nsec")
		with self.assertRaises(bech32.Bech32Error):
			bech32.decode_key(NIP19_NSEC[:-1] + ("q" if NIP19_NSEC[-1] != "q" else "p"), "nsec")

	def test_nevent_round_trip(self):
		event_id = bytes(range(32))
		text = bech32.nevent(event_id, relays=["wss://relay.example"], author=bytes(32), kind=1)
		hrp, data = bech32.decode(text)
		self.assertEqual(hrp, "nevent")
		self.assertEqual(data[:34], bytes([0, 32]) + event_id)
		self.assertIn(b"wss://relay.example", data)


class RelayUrlTests(unittest.TestCase):
	def test_accepted(self):
		self.assertEqual(nostr.normalise_relay(" WSS://Relay.Example/ "), "wss://relay.example")
		self.assertEqual(nostr.normalise_relay("ws://127.0.0.1:7000"), "ws://127.0.0.1:7000")

	def test_refused(self):
		for url in ("https://relay.example", "ws://relay.example", "wss://user:pw@relay.example",
				"javascript:alert(1)", "wss://", "", "wss://relay.example/#x", "x" * 300):
			with self.subTest(url=url):
				self.assertIsNone(nostr.normalise_relay(url))
		self.assertIsNone(nostr.normalise_relay("ws://127.0.0.1:7000", allow_loopback_ws=False))


class EventTests(unittest.TestCase):
	def test_prepare_signed_event(self):
		p = platform(["wss://relay.example"], min_ok=1)
		event = p.prepare("Hello #Zope and #zope and #Nostr\x07", "https://example.org/post")["event"]
		self.assertTrue(nostr.verify_event(event))
		self.assertEqual(event["kind"], 1)
		self.assertEqual(event["pubkey"], bip340.pubkey(TEST_SECKEY).hex())
		self.assertEqual(event["content"], "Hello #Zope and #zope and #Nostr\nhttps://example.org/post")
		self.assertEqual(event["tags"], [["t", "zope"], ["t", "nostr"]])
		self.assertEqual(p.identify(), bech32.npub(bip340.pubkey(TEST_SECKEY)))

	def test_tampered_event_fails(self):
		event = platform(["wss://relay.example"], min_ok=1).prepare("Hi")["event"]
		self.assertFalse(nostr.verify_event(dict(event, content="Changed")))
		self.assertFalse(nostr.verify_event(dict(event, sig="00" * 64)))

	def test_link_already_in_text(self):
		event = platform(["wss://relay.example"], min_ok=1).prepare("See https://x.org", "https://x.org")["event"]
		self.assertEqual(event["content"], "See https://x.org")

	def test_config_errors(self):
		with self.assertRaises(ConfigError):
			nostr.Nostr({"relays": ["wss://relay.example"]}, {"nsec": "nsec1invalid"}).validate()
		with self.assertRaises(ConfigError):
			nostr.Nostr({"relays": ["http://relay.example"]}, {"nsec": TEST_NSEC}).validate()
		with self.assertRaises(ConfigError):
			nostr.Nostr({"relays": []}, {"nsec": TEST_NSEC}).validate()
		with self.assertRaises(ConfigError):
			nostr.Nostr({"relays": ["wss://relay.example"]}, {}).validate()

	def test_check(self):
		p = platform(["wss://relay.example"], min_ok=1)
		self.assertFalse(p.check("   ")["ok"])
		self.assertEqual(p.check("abc", "https://x.org")["length"], len("abc\nhttps://x.org"))


class SendTests(unittest.TestCase):
	def setUp(self):
		self.relays = []

	def tearDown(self):
		for relay in self.relays:
			relay.close()

	def relay(self, mode="ok", stored=()):
		relay = MockRelay(mode, stored)
		self.relays.append(relay)
		return relay

	def test_all_accept(self):
		relays = [self.relay(), self.relay(), self.relay("duplicate")]
		p = platform([r.url for r in relays], min_ok=2)
		payload = p.prepare("Hello relays")
		result = p.send(payload)
		self.assertEqual(result["remote_id"], payload["event"]["id"])
		self.assertTrue(result["url"].startswith("https://njump.me/nevent1"))
		self.assertEqual(result["details"]["accepted"], 3)
		for relay in relays:
			self.assertEqual(relay.received, [payload["event"]])

	def test_retry_sends_the_same_event(self):
		relay = self.relay()
		p = platform([relay.url], min_ok=1)
		payload = p.prepare("Once")
		p.send(payload)
		p.send(payload)
		self.assertEqual(relay.received[0]["id"], relay.received[1]["id"])

	def test_permanent_when_all_failures_permanent(self):
		relays = [self.relay(), self.relay("blocked"), self.relay("blocked")]
		p = platform([r.url for r in relays], min_ok=2)
		with self.assertRaises(PermanentError) as cm:
			p.send(p.prepare("Hello"))
		self.assertEqual(cm.exception.details["accepted"], 1)
		messages = [r["message"] for r in cm.exception.details["relays"].values()]
		self.assertIn("blocked: <script>not welcome</script>", messages)

	def test_temporary_when_some_failures_temporary(self):
		relays = [self.relay(), self.relay("ratelimited"), self.relay("silent")]
		p = platform([r.url for r in relays], min_ok=2)
		started = time.monotonic()
		with self.assertRaises(TemporaryError) as cm:
			p.send(p.prepare("Hello"))
		self.assertLess(time.monotonic() - started, 6)
		statuses = sorted(r["message"] for r in cm.exception.details["relays"].values())
		self.assertIn("timeout", statuses)

	def test_unreachable_relay(self):
		relay = self.relay()
		url = relay.url
		relay.close()
		self.relays.remove(relay)
		with self.assertRaises(TemporaryError):
			platform([url], min_ok=1).send(platform([url], min_ok=1).prepare("Hello"))

	def test_import_relays(self):
		pub = bip340.pubkey(TEST_SECKEY).hex()

		def relay_list(created_at, tags, forge=False):
			event = {"pubkey": pub, "created_at": created_at, "kind": 10002, "tags": tags, "content": ""}
			event["id"] = nostr.event_id(event)
			event["sig"] = bip340.sign(TEST_SECKEY, bytes.fromhex(event["id"])).hex()
			if forge:
				event["tags"] = [["r", "wss://evil.example"]]
			return event

		good = relay_list(1700000000, [
			["r", "wss://write.example", "write"],
			["r", "wss://both.example/"],
			["r", "wss://read.example", "read"],
			["r", "http://not-a-relay.example"],
			["r", "wss://both.example"],
		])
		forged = relay_list(1800000000, [["r", "wss://ok.example"]], forge=True)
		index = self.relay("ok", stored=[good, forged])
		p = platform(["wss://relay.example"], min_ok=1, index_relays=[index.url])
		result = p.run_action("import_relays")
		self.assertEqual(result["proposed"], {"relays": ["wss://write.example", "wss://both.example"]})
		self.assertEqual(result["read_only"], ["wss://read.example"])
		self.assertIn("2023-11-14", result["message"])

	def test_connection(self):
		up = self.relay()
		down = self.relay()
		down_url = down.url
		down.close()
		self.relays.remove(down)
		result = platform([up.url, down_url], min_ok=1).test_connection()
		self.assertTrue(result["ok"])
		self.assertEqual(result["relays"][up.url], "reachable")
		self.assertNotEqual(result["relays"][down_url], "reachable")
		self.assertEqual(up.received, [])
		self.assertFalse(platform([up.url, down_url], min_ok=2).test_connection()["ok"])

	def test_import_relays_nothing_found(self):
		index = self.relay("ok", stored=[])
		p = platform(["wss://relay.example"], min_ok=1, index_relays=[index.url])
		result = p.run_action("import_relays")
		self.assertEqual(result["proposed"], {})


if __name__ == "__main__":
	unittest.main()
