# Copyright (c) 2017, 2020 Pieter Wuille
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

"""Bech32 (BIP-173) and the NIP-19 Nostr encodings: npub, nsec, nevent.

After the BIP-173 reference code. NIP-19 strings can be longer than BIP-173's 90 characters
(nevent with relay hints), so no length limit is applied when decoding.
"""

CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)


class Bech32Error(ValueError):
	"""Not a valid bech32 string, or not the expected NIP-19 type."""


def _polymod(values):
	chk = 1
	for value in values:
		top = chk >> 25
		chk = (chk & 0x1FFFFFF) << 5 ^ value
		for i in range(5):
			chk ^= _GEN[i] if ((top >> i) & 1) else 0
	return chk


def _hrp_expand(hrp):
	return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def _convertbits(data, frombits, tobits, pad):
	acc = 0
	bits = 0
	ret = []
	maxv = (1 << tobits) - 1
	for value in data:
		if value < 0 or value >> frombits:
			raise Bech32Error("invalid data")
		acc = (acc << frombits) | value
		bits += frombits
		while bits >= tobits:
			bits -= tobits
			ret.append((acc >> bits) & maxv)
	if pad:
		if bits:
			ret.append((acc << (tobits - bits)) & maxv)
	elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
		raise Bech32Error("invalid padding")
	return ret


def encode(hrp, data):
	"""Bech32 string for hrp and data (bytes)."""
	values = _convertbits(data, 8, 5, True)
	polymod = _polymod(_hrp_expand(hrp) + values + [0] * 6) ^ 1
	checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
	return hrp + "1" + "".join(CHARSET[d] for d in values + checksum)


def decode(text):
	"""(hrp, data bytes) of a bech32 string. Raises Bech32Error."""
	if not isinstance(text, str):
		raise Bech32Error("not a string")
	text = text.strip()
	if text.lower() != text and text.upper() != text:
		raise Bech32Error("mixed case")
	text = text.lower()
	pos = text.rfind("1")
	if pos < 1 or pos + 7 > len(text):
		raise Bech32Error("no separator or checksum")
	if any(ord(c) < 33 or ord(c) > 126 for c in text):
		raise Bech32Error("invalid character")
	hrp = text[:pos]
	try:
		values = [CHARSET.index(c) for c in text[pos + 1:]]
	except ValueError:
		raise Bech32Error("invalid character") from None
	if _polymod(_hrp_expand(hrp) + values) != 1:
		raise Bech32Error("wrong checksum")
	return hrp, bytes(_convertbits(values[:-6], 5, 8, False))


def decode_key(text, kind):
	"""32 key bytes from an "npub…"/"nsec…" string (kind "npub" or "nsec"), or from 64 hex characters."""
	text = (text or "").strip()
	if len(text) == 64:
		try:
			return bytes.fromhex(text)
		except ValueError:
			raise Bech32Error("not hex") from None
	hrp, data = decode(text)
	if hrp != kind or len(data) != 32:
		raise Bech32Error(f"not an {kind}")
	return data


def npub(pubkey):
	"""npub string of a 32-byte public key."""
	return encode("npub", pubkey)


def nevent(event_id, relays=(), author=None, kind=None):
	"""nevent string (NIP-19 TLV): event id, relay hints, optional author and kind."""
	data = bytes([0, 32]) + event_id
	for relay in relays:
		raw = relay.encode("ascii")
		if len(raw) < 256:
			data += bytes([1, len(raw)]) + raw
	if author is not None:
		data += bytes([2, 32]) + author
	if kind is not None:
		data += bytes([3, 4]) + kind.to_bytes(4, "big")
	return encode("nevent", data)
