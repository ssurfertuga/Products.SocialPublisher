"""Common interface of all platform modules (DESIGN.md, section 5.1).

A platform object is made fresh for every call from an account's settings and secrets. It is never
stored in the ZODB, so removing a platform module can never break stored objects.
"""

from dataclasses import dataclass


class PlatformError(Exception):
	"""Base class of all errors a platform raises. details: plain data for the log (no secrets)."""

	def __init__(self, message, details=None):
		super().__init__(message)
		self.details = details or {}


class TemporaryError(PlatformError):
	"""Timeout, 5xx, rate limit, relay unreachable: worth retrying later."""


class PermanentError(PlatformError):
	"""Invalid key, rejected text, duplicate: retrying will not help."""


class BudgetError(PlatformError):
	"""The account's budget is used up, or the platform reports no credits."""


class ConfigError(PlatformError):
	"""A required setting is missing or malformed. Raised before anything is sent."""


class UnknownOutcomeError(PlatformError):
	"""The request went out but no answer came back: the post may or may not exist.
	Never retried automatically (DESIGN.md, section 7.2)."""


@dataclass(frozen=True)
class Field:
	"""One setting of an account, shown in the Accounts tab."""

	id: str
	label: str
	type: str = "string"                    # string | lines | int | float | boolean
	secret: bool = False                    # stored apart, write-only in the ZMI, never returned
	required: bool = False
	default: object = None
	advanced: bool = False                  # shown folded away in the Accounts tab
	help: str = ""


@dataclass(frozen=True)
class Action:
	"""A button for an account in the Accounts tab (e.g. "Import my relays")."""

	id: str
	label: str


class Platform:
	"""Base class. Subclasses set the class attributes and implement check, prepare and send."""

	id = ""                                 # stored with every account: never changes
	title = ""
	max_length = None                       # None = no limit
	fields = ()
	actions = ()
	safe_to_resend = False                  # True if sending the same payload twice can't create two posts
	uses_authorization = False              # True: the owner connects the account in the browser (OAuth 2.0)
	media_support = False                   # True: implements check_media, upload_media, dry_media
	balance_support = False                 # True: implements balance() (prepaid credits at the platform)
	public_base = ""                        # set by the core: the object's public https address, "" if none
	public_file = None                      # set by the core: public_file(bytes or stream, content type) -> temporary https URL
	media_required = False                  # True: a post needs at least one image or video (Instagram)
	media_at_send = False                   # True: send(payload, media=sources) gets the files (no separate upload)

	def __init__(self, settings, secrets, timeout=10, tokens=None):
		self.settings = dict(settings or {})
		self.secrets = dict(secrets or {})
		self.tokens = dict(tokens or {})    # from the authorization (uses_authorization); stored by the core
		self.timeout = timeout

	def setting(self, field_id):
		"""A setting, or its field default."""
		for field in self.fields:
			if field.id == field_id:
				if field.secret:
					return self.secrets.get(field_id, field.default)
				return self.settings.get(field_id, field.default)
		raise KeyError(field_id)

	def validate(self):
		"""Raise ConfigError if a required setting is missing. Platforms extend this."""
		missing = [
			field.label for field in self.fields
			if field.required and self.setting(field.id) in (None, "", [], ())
		]
		if missing:
			raise ConfigError("missing: " + ", ".join(missing))

	def check(self, text, link=None):
		"""No network. Returns {"ok", "length", "max_length", "warnings"}."""
		raise NotImplementedError

	def prepare(self, text, link=None, media=None):
		"""Build the payload exactly as it will be sent (no secrets in it). media: what upload_media (or, in a dry
		run, dry_media) returned."""
		raise NotImplementedError

	# Media (images, video). sources: lib.media.MediaSource objects; the core fetches them before
	# upload_media and the dry run, so their info has size, type and sha256 then.

	def check_media(self, sources):
		"""No network. Raise PermanentError if the platform cannot post these files; return warnings."""
		if sources:
			raise PermanentError(f"{self.title} cannot post images or video")
		return []

	def upload_media(self, sources):
		"""Make the files available on the platform (network, but no post). Returns references for prepare."""
		raise NotImplementedError

	def dry_media(self, sources):
		"""References for prepare in a dry run: what would be uploaded, without uploading."""
		raise NotImplementedError

	def send(self, payload):
		"""Send once. Returns {"remote_id", "url", "details"} or raises a PlatformError."""
		raise NotImplementedError

	def estimate_cost(self, payload):
		"""Estimated cost in USD of sending payload (0 for free platforms)."""
		return 0.0

	def test_connection(self):
		"""Check the credentials with the platform without posting. Returns {"ok", "message"}."""
		raise NotImplementedError

	def balance(self):
		"""The account's prepaid credit at the platform, asked from the platform (network, never posts).
		Platforms with balance_support return {"total": float (spendable), "currency": "USD",
		"parts": [(label, amount)], "grants": [{"amount", "expires"}]}; the core then refuses to send while
		total is below the publisher's min_balance_usd. Others return None. Raises PlatformError on failure."""
		return None

	def run_action(self, action_id):
		"""Run an account action. Returns {"message", "proposed": {field: value}}; saves nothing."""
		raise NotImplementedError

	def identify(self):
		"""Public text that shows which key is stored (e.g. the npub), or ""."""
		return ""

	def account_max_length(self):
		"""The longest post this account may make (characters, the platform's own count), or None for no limit.
		From what is stored for the account (no network): platforms whose limit depends on the account (X Premium)
		learn it when connecting or testing the connection. check() must use it."""
		return self.max_length

	def limit_note(self):
		"""Short text for the Compose tab about where the limit comes from, or ""."""
		return ""

	def profile_url(self):
		"""Public web page of the account (e.g. a Nostr profile viewer), or ""."""
		return ""

	# Accounts connected in the browser (uses_authorization = True). The core stores self.tokens and
	# saves what these methods return; the platform never stores anything itself.

	def callback_url(self, default):
		"""The redirect address to send to the platform; default is the object's own oauth_callback."""
		return default

	def start_authorization(self, redirect_uri, state):
		"""(URL to send the browser to, private data the core keeps until the browser comes back)."""
		raise NotImplementedError

	def finish_authorization(self, code, redirect_uri, private):
		"""Exchange the code from the browser for tokens. Returns the new tokens."""
		raise NotImplementedError

	def needs_refresh(self):
		"""True if the tokens must be refreshed before the next request."""
		return False

	def refresh_tokens(self):
		"""Refresh the tokens. Returns the new tokens (the core saves them at once, in its own commit)."""
		raise NotImplementedError

	def revoke_tokens(self):
		"""Tell the platform the tokens are no longer used. Best effort: never raises."""

	def connection_status(self):
		"""Text for the Accounts tab, e.g. "connected as @name", or "" if not connected."""
		return ""
