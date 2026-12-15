"""BIP-340 signer against the official test vectors, with both back ends."""

import csv
import os
import unittest

from Products.SocialPublisher.lib import bip340

VECTORS = os.path.join(os.path.dirname(__file__), "data", "bip340-test-vectors.csv")


def load_vectors():
	with open(VECTORS, newline="") as f:
		return list(csv.DictReader(f))


class PythonBackend:
	"""Forces the built-in pure-Python code, also when coincurve is installed."""

	def __enter__(self):
		self.saved = bip340.coincurve
		bip340.coincurve = None

	def __exit__(self, *exc):
		bip340.coincurve = self.saved


class VectorTests:
	def run_vectors(self):
		vectors = load_vectors()
		self.assertEqual(len(vectors), 19)
		for v in vectors:
			with self.subTest(index=v["index"], comment=v["comment"]):
				pub = bytes.fromhex(v["public key"])
				msg = bytes.fromhex(v["message"])
				sig = bytes.fromhex(v["signature"])
				expected = v["verification result"] == "TRUE"
				if v["secret key"]:
					seckey = bytes.fromhex(v["secret key"])
					self.assertEqual(bip340.pubkey(seckey), pub)
					made = bip340.sign(seckey, msg, bytes.fromhex(v["aux_rand"]))
					self.assertEqual(made, sig)
				self.assertEqual(bip340.verify(pub, msg, sig), expected)

	def test_random_aux_signature_verifies(self):
		seckey = bytes.fromhex("B7E151628AED2A6ABF7158809CF4F3C762E7160F38B4DA56A784D9045190CFEF")
		msg = bytes(32)
		sig = bip340.sign(seckey, msg)
		self.assertTrue(bip340.verify(bip340.pubkey(seckey), msg, sig))
		self.assertFalse(bip340.verify(bip340.pubkey(seckey), b"\x01" + msg[1:], sig))

	def test_bad_keys(self):
		for bad in (b"", bytes(32), bytes.fromhex("FF" * 32), "not bytes"):
			with self.assertRaises(bip340.SignatureError):
				bip340.sign(bad, bytes(32), bytes(32))


class PythonBackendTests(VectorTests, unittest.TestCase):
	def run(self, result=None):
		with PythonBackend():
			return super().run(result)

	def test_vectors(self):
		self.run_vectors()


@unittest.skipIf(bip340.coincurve is None, "coincurve is not installed")
class CoincurveBackendTests(VectorTests, unittest.TestCase):
	def test_vectors(self):
		self.run_vectors()


if __name__ == "__main__":
	unittest.main()
