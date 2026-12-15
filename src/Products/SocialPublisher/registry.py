"""Finds the installed platform modules (DESIGN.md, section 5.3).

Built-in modules are listed in BUILTIN; other packages add platforms through the entry point
group "Products.SocialPublisher.platforms". A module that fails to import is reported, never raised:
a missing platform must not break the object or the site.
"""

import importlib
import logging
from importlib.metadata import entry_points

LOG = logging.getLogger("Products.SocialPublisher")

ENTRY_POINT_GROUP = "Products.SocialPublisher.platforms"

BUILTIN = {
	"bluesky": "Products.SocialPublisher.platforms.bluesky:Bluesky",
	"facebook": "Products.SocialPublisher.platforms.meta:Facebook",
	"instagram": "Products.SocialPublisher.platforms.meta:Instagram",
	"linkedin": "Products.SocialPublisher.platforms.linkedin:LinkedIn",
	"nostr": "Products.SocialPublisher.platforms.nostr:Nostr",
	"telegram": "Products.SocialPublisher.platforms.telegram:Telegram",
	"x": "Products.SocialPublisher.platforms.x:X",
}

_cache = None


def _load(spec):
	module_name, _, class_name = spec.partition(":")
	module = importlib.import_module(module_name)
	return getattr(module, class_name)


def platforms():
	"""{platform id: Platform class or None} plus {platform id: error text} for those that failed."""
	global _cache
	if _cache is not None:
		return _cache
	found = {}
	errors = {}
	specs = dict(BUILTIN)
	for ep in entry_points(group=ENTRY_POINT_GROUP):
		specs.setdefault(ep.name, ep.value)
	for platform_id, spec in sorted(specs.items()):
		try:
			found[platform_id] = _load(spec)
		except Exception as exc:
			errors[platform_id] = f"{type(exc).__name__}: {exc}"[:200]
			LOG.warning("platform %s not available: %s", platform_id, errors[platform_id])
	_cache = (found, errors)
	return _cache


def get(platform_id):
	"""The Platform class for platform_id, or None if it is not installed."""
	return platforms()[0].get(platform_id)
