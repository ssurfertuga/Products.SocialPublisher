"""For Products.ZInSync: what is copied between servers. Loaded only by ZInSync, so SocialPublisher works without it."""

from Products.ZInSync.content import plain
from Products.ZInSync.handlers import TypeHandler
from Products.ZInSync.wire import CannotCopy

from Products.SocialPublisher import permissions
from Products.SocialPublisher.zmi import ACCOUNT_ID

OF_THIS_SERVER = (
	"dry_run", "public_address",
	"_accounts",               # copied apart, without the switch of each account
	"_secrets", "_tokens", "_pending_auth", "_csrf_key", "_media", "_drafts", "_claims", "_entries", "_ledger", "_schema_version", "_last_queue_run",
)
KINDS = {"platform": str, "title": str, "default": bool, "settings": dict}


def accounts_of(obj):
	"""{account id: its settings} without the switch that turns it on. Passwords, keys and tokens are stored elsewhere and are not read."""
	return {aid: {name: value for name, value in account.items() if name != "enabled"} for aid, account in (getattr(obj, "_accounts", None) or {}).items()}


class SocialPublisherHandler(TypeHandler):
	"""The settings and the list of accounts are copied. Keys, connections, dry run, log, accounting and drafts stay on each server.

	A copy can't post: a new object is in dry run, and a new account is switched off and has no keys."""

	classes = ("Products.SocialPublisher.publisher.SocialPublisher",)
	labels = {
		"title": "title", "duplicate_window": "minutes without the same post", "timeout": "waiting time", "log_size": "entries in the log", "media_max_mb": "largest file",
		"min_balance_usd": "least balance",
	}
	ignored = own = OF_THIS_SERVER           # "ignored" is for ZInSync before 1.0.0, which doesn't know "own"
	extra_label = "accounts"
	change_permission = permissions.MANAGE_ACCOUNTS

	def extra(self, obj, state):
		return {f"account {aid}": plain(account) for aid, account in accounts_of(obj).items()}

	def pack_extra(self, obj):
		return {"accounts": accounts_of(obj)}

	def rebuild(self, obj, extra, data):
		"""The keys of an account that is missing in the copy are kept: if the copy is undone, the account has them again."""
		arrived = extra.get("accounts", {})
		if not isinstance(arrived, dict):
			raise CannotCopy("its list of accounts is damaged")
		present, accounts = getattr(obj, "_accounts", None) or {}, {}
		for aid, account in arrived.items():
			if not isinstance(aid, str) or not ACCOUNT_ID.match(aid) or not isinstance(account, dict) or set(account) - set(KINDS) or any(not isinstance(account.get(name), kind) for name, kind in KINDS.items()):
				raise CannotCopy("its list of accounts is damaged")
			before = present.get(aid) or {}
			accounts[aid] = {**account, "enabled": bool(before.get("enabled")) and before.get("platform") == account["platform"]}
		obj._accounts = accounts
