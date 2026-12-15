"""BIP-340 Schnorr signatures on secp256k1, as Nostr uses them (NIP-01).

Two back ends, same results:
- coincurve (libsecp256k1, constant time), used automatically when it is installed;
- a built-in pure-Python implementation after the BIP-340 reference code, used otherwise.

The pure-Python code is correct (checked against the official BIP-340 test vectors) but not constant
time: in theory, the time a signature takes could reveal something about the key to someone who can
measure very many signatures precisely. A website signing a few posts gives no such chance; the README
still recommends installing coincurve where it installs ("Products.SocialPublisher[coincurve]").

Decision 2026-12-14 (DESIGN.md): built-in signer, coincurve when available.
"""

import hashlib
import os

try:
	import coincurve
	BACKEND = "coincurve"
except ImportError:
	coincurve = None
	BACKEND = "python"

P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (
	0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
	0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


class SignatureError(ValueError):
	"""Invalid key, invalid input, or a signature that does not verify after signing."""


def tagged_hash(tag, data):
	tag_hash = hashlib.sha256(tag.encode()).digest()
	return hashlib.sha256(tag_hash + tag_hash + data).digest()


# Pure-Python curve arithmetic (affine coordinates, None = point at infinity)

def _point_add(p1, p2):
	if p1 is None:
		return p2
	if p2 is None:
		return p1
	if p1[0] == p2[0] and p1[1] != p2[1]:
		return None
	if p1 == p2:
		lam = (3 * p1[0] * p1[0] * pow(2 * p1[1], -1, P)) % P
	else:
		lam = ((p2[1] - p1[1]) * pow(p2[0] - p1[0], -1, P)) % P
	x3 = (lam * lam - p1[0] - p2[0]) % P
	return (x3, (lam * (p1[0] - x3) - p1[1]) % P)


def _point_mul(point, scalar):
	result = None
	for i in range(256):
		if (scalar >> i) & 1:
			result = _point_add(result, point)
		point = _point_add(point, point)
	return result


def _lift_x(x):
	if x >= P:
		return None
	y_sq = (pow(x, 3, P) + 7) % P
	y = pow(y_sq, (P + 1) // 4, P)
	if pow(y, 2, P) != y_sq:
		return None
	return (x, y if y & 1 == 0 else P - y)


def _int(b):
	return int.from_bytes(b, "big")


def _bytes(i):
	return i.to_bytes(32, "big")


def _check_seckey(seckey):
	if not isinstance(seckey, bytes) or len(seckey) != 32:
		raise SignatureError("the secret key must be 32 bytes")
	d0 = _int(seckey)
	if not 1 <= d0 <= N - 1:
		raise SignatureError("the secret key is out of range")
	return d0


# Public functions

def pubkey(seckey):
	"""The 32-byte x-only public key of a 32-byte secret key."""
	d0 = _check_seckey(seckey)
	if coincurve is not None:
		return coincurve.PublicKeyXOnly.from_secret(seckey).format()
	return _bytes(_point_mul(G, d0)[0])


def sign(seckey, msg, aux_rand=None):
	"""BIP-340 signature (64 bytes) of msg (bytes) with a 32-byte secret key.

	aux_rand: 32 bytes of fresh randomness; taken from os.urandom when not given (tests pass fixed values).
	The signature is verified before it is returned.
	"""
	d0 = _check_seckey(seckey)
	if aux_rand is None:
		aux_rand = os.urandom(32)
	if not isinstance(aux_rand, bytes) or len(aux_rand) != 32:
		raise SignatureError("aux_rand must be 32 bytes")
	if coincurve is not None:
		sig = coincurve.PrivateKey(seckey).sign_schnorr(msg, aux_rand)
	else:
		point = _point_mul(G, d0)
		d = d0 if point[1] & 1 == 0 else N - d0
		t = _bytes(d ^ _int(tagged_hash("BIP0340/aux", aux_rand)))
		k0 = _int(tagged_hash("BIP0340/nonce", t + _bytes(point[0]) + msg)) % N
		if k0 == 0:
			raise SignatureError("nonce is zero; try again with other aux_rand")
		r_point = _point_mul(G, k0)
		k = k0 if r_point[1] & 1 == 0 else N - k0
		e = _int(tagged_hash("BIP0340/challenge", _bytes(r_point[0]) + _bytes(point[0]) + msg)) % N
		sig = _bytes(r_point[0]) + _bytes((k + e * d) % N)
	if not verify(pubkey(seckey), msg, sig):
		raise SignatureError("the signature did not verify")
	return sig


def verify(pub, msg, sig):
	"""True if sig (64 bytes) is a valid BIP-340 signature of msg by the x-only public key pub (32 bytes)."""
	if not (isinstance(pub, bytes) and len(pub) == 32 and isinstance(sig, bytes) and len(sig) == 64):
		return False
	if coincurve is not None:
		try:
			return coincurve.PublicKeyXOnly(pub).verify(sig, msg)
		except (ValueError, TypeError):
			return False
	point = _lift_x(_int(pub))
	r = _int(sig[:32])
	s = _int(sig[32:])
	if point is None or r >= P or s >= N:
		return False
	e = _int(tagged_hash("BIP0340/challenge", sig[:32] + pub + msg)) % N
	r_point = _point_add(_point_mul(G, s), _point_mul(point, N - e))
	if r_point is None or r_point[1] & 1 != 0 or r_point[0] != r:
		return False
	return True
