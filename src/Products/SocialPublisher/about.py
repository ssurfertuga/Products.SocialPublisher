"""Author, licence and credits, shown in the About tab. One place for these facts."""

import os
import re
from importlib import metadata

AUTHOR = "Hugo Ramos"
COPYRIGHT = "Copyright (c) 2026 Hugo Ramos. Licensed under the Zope Public License (ZPL) 2.1."
LICENSE_NAME = "Zope Public License (ZPL), Version 2.1"
LICENSE_SPDX = "ZPL-2.1"
LICENSE_URL = "https://opensource.org/license/zpl-2-1"

CREDITS = (
	("Zope", "the application server this product runs in, by the Zope Foundation and contributors", "ZPL 2.1"),
	("websockets", "Nostr relay connections, by Aymeric Augustin and contributors", "BSD 3-Clause License"),
	("coincurve (optional)", "faster Nostr signatures through libsecp256k1, by Ofek Lev and contributors",
		"MIT or Apache 2.0 License"),
	("BIP-340 reference code", "basis of lib/bip340.py (Schnorr signatures), by Pieter Wuille, Jonas Nick and Tim Ruffing",
		"BSD 2-Clause, MIT or CC0 1.0 (CC0 1.0 used)"),
	("BIP-173 reference code", "basis of lib/bech32.py (npub and nsec keys), by Pieter Wuille", "MIT License (notice below)"),
)

SPECIAL_THANKS = (
	("fiatjaf", "creator of Nostr, for his contribution to open source, liberty and freedom of speech around the world."),
	("Pip and Vlad", "who built and designed npub.world, for that wonderful service to find people on Nostr."),
)

HERE = os.path.dirname(__file__)


def version():
	try:
		return metadata.version("Products.SocialPublisher")
	except metadata.PackageNotFoundError:
		return ""


STAGES = {"a": "alpha", "b": "beta", "rc": "release candidate"}


def version_label(number=None):
	"""The version in words, e.g. "1.0.0 release candidate 1 (1.0.0rc1)"; the bare number when final."""
	number = version() if number is None else number
	match = re.fullmatch(r"(\d+(?:\.\d+)*)(a|b|rc)(\d+)", number or "")
	if match:
		return f"{match.group(1)} {STAGES[match.group(2)]} {match.group(3)} ({number})"
	return number


def license_text():
	with open(os.path.join(HERE, "LICENSE.txt"), encoding="utf-8") as stream:
		return stream.read()


def notices_text():
	with open(os.path.join(HERE, "THIRD_PARTY_NOTICES.txt"), encoding="utf-8") as stream:
		return stream.read()
