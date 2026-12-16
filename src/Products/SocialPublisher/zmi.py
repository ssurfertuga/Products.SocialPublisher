"""ZMI pages (Compose, Accounts, Log) and their form handlers (DESIGN.md, section 8).

A mixin of SocialPublisher: only that class's path is stored in the ZODB, so this module can change freely.
Every form handler: POST only (zpublish), permission checked, CSRF token checked. Pages are DTML files in
www/; every value from outside is passed through html_quote there (decision 8).
"""

import json
import logging
import re
import secrets
import time
from datetime import datetime
from datetime import timezone
from urllib.parse import parse_qs
from urllib.parse import quote
from urllib.parse import urlsplit

from AccessControl import getSecurityManager
from AccessControl.Permissions import view_management_screens
from AccessControl.class_init import InitializeClass
from AccessControl.SecurityInfo import ClassSecurityInfo
from App.special_dtml import DTMLFile
from ZPublisher import zpublish

from Products.SocialPublisher import about
from Products.SocialPublisher import permissions
from Products.SocialPublisher import registry
from Products.SocialPublisher.platforms.base import PlatformError

ACCOUNT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
LOG = logging.getLogger("Products.SocialPublisher")
LOG_PAGE_SIZE = 50
LEDGER_PAGE_SIZE = 500
AUTH_PENDING_MAX = 600


def _short(text, limit=300):
	return "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in str(text))[:limit]


def _safe_url(url):
	"""The URL if it is https:// (links in the ZMI are only made for those), else ""."""
	url = str(url or "")
	return url if url.startswith("https://") else ""


DETAIL_LABELS = {
	"status": "HTTP status",
	"detail": "Answer",
	"rate_limit_reset": "Rate limit resets at (epoch)",
}


def _details(details):
	"""A platform's result details as readable rows: (relay rows, relay summary, other rows).

	Relay results ({"relays": {url: {"ok", "permanent", "message"}}, "accepted", "needed"}) become one row per
	relay; any other key becomes "label: value". Values are shortened plain text; the page escapes them.
	"""
	if not isinstance(details, dict):
		return [], "", ([{"d_label": "Details", "d_value": _short(details, 500)}] if details else [])
	relays = []
	raw = details.get("relays")
	if isinstance(raw, dict):
		for url, result in sorted(raw.items(), key=lambda item: (not (item[1] or {}).get("ok"), item[0])):
			result = result if isinstance(result, dict) else {}
			relays.append({
				"rl_url": _short(url, 200),
				"rl_ok": bool(result.get("ok")),
				"rl_permanent": bool(result.get("permanent")) and not result.get("ok"),
				"rl_message": _short(result.get("message", ""), 200),
			})
	summary = ""
	if relays:
		accepted = details.get("accepted", sum(1 for r in relays if r["rl_ok"]))
		summary = f"{accepted} of {len(relays)} relays accepted"
		if details.get("needed"):
			summary += f", {details['needed']} needed"
	others = [
		{"d_label": DETAIL_LABELS.get(key, str(key).replace("_", " ")), "d_value": _short(value, 300)}
		for key, value in details.items()
		if key not in ("relays", "accepted", "needed") and value not in (None, "", {}, [])
	]
	return relays, summary, others


def _payload_text(payload):
	"""A prepared payload as indented JSON (for Nostr the signed event exactly as relays receive it)."""
	if not payload:
		return ""
	try:
		text = json.dumps(payload, indent="\t", ensure_ascii=False, sort_keys=False)
	except (TypeError, ValueError):
		text = str(payload)
	return "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text)[:4000]


def parse_when(text):
	"""yyyy/mm/dd or yyyy/mm/dd hh:mm (UTC) → epoch seconds. ValueError with a readable message."""
	for pattern in ("%Y/%m/%d %H:%M", "%Y/%m/%d"):
		try:
			return datetime.strptime(text.strip(), pattern).replace(tzinfo=timezone.utc).timestamp()
		except ValueError:
			continue
	raise ValueError(f"the date must be yyyy/mm/dd or yyyy/mm/dd hh:mm (UTC), not {_short(text, 40)!r}")


def show_time(ts):
	"""Epoch seconds → yyyy/mm/dd hh:mm UTC for the ZMI pages; "" for none."""
	if not ts:
		return ""
	return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y/%m/%d %H:%M UTC")


def _hint(value):
	"""Last 4 characters of a long secret, so two keys can be told apart; nothing for short values."""
	value = str(value or "")
	return "…" + value[-4:] if len(value) >= 20 else ""


def _convert(field, raw):
	"""Form value → stored value for a field type. Raises ValueError with a readable message."""
	if field.type == "lines":
		if isinstance(raw, (list, tuple)):
			lines = raw
		else:
			lines = str(raw or "").splitlines()
		return [line.strip() for line in lines if line.strip()]
	if field.type == "int":
		raw = str(raw or "").strip()
		return int(raw) if raw else None
	if field.type == "float":
		raw = str(raw or "").strip().replace(",", ".")
		return float(raw) if raw else None
	if field.type == "boolean":
		return bool(raw)
	return str(raw or "").strip()


def _display(field, value):
	if value is None:
		return ""
	if field.type == "lines":
		return "\n".join(str(v) for v in value)
	if field.type == "boolean":
		return "1" if value else ""
	return str(value)


class ZMIMixin:
	security = ClassSecurityInfo()

	_compose_page = DTMLFile("www/compose", globals())
	_accounts_page = DTMLFile("www/accounts", globals())
	_log_page = DTMLFile("www/log", globals())
	_accounting_page = DTMLFile("www/accounting", globals())
	_credits_page = DTMLFile("www/credits", globals())

	# Shared page data

	def _limit_text(self, account_id):
		"""Compose: the account's own post limit, from stored data (no network)."""
		try:
			platform = self._make_platform(account_id)
			limit = platform.account_max_length()
			note = platform.limit_note()
		except PlatformError:
			return ""
		text = f"max {limit:,} characters" if limit else "no character limit"
		return f"{text} ({note})" if note else text

	def _account_choices(self):
		choices = []
		for a in self.accounts():
			if not (a["enabled"] and a["installed"]):
				continue
			cls = registry.get(self._accounts[a["id"]].get("platform"))
			choices.append({
				"choice_id": a["id"], "choice_title": a["title"], "choice_platform": a["platform"], "choice_default": a["default"],
				"choice_platform_title": cls.title if cls else a["platform"],
				"choice_limit": self._limit_text(a["id"]),
			})
		return choices

	def _page_common(self, REQUEST, message="", error=""):
		return {
			"csrf_token": self._csrf_token(),
			"is_dry_run": bool(self.dry_run),
			"message": _short(message, 1000),
			"error": _short(error, 1000),
		}

	def _form_check(self, REQUEST):
		self._upgrade()
		self._check_csrf(REQUEST)

	# Compose

	@security.protected(permissions.POST)
	@zpublish(methods="POST")
	def manage_countText(self, REQUEST, text="", link="", accounts=()):
		"""Compose counter: each ticked account's own length check (platform.check with the account's own limit,
		no network), and the smallest room left among them, as JSON. No ticked account: only the length."""
		self._form_check(REQUEST)
		response = REQUEST.RESPONSE
		response.setHeader("Content-Type", "application/json; charset=utf-8")
		response.setHeader("Cache-Control", "no-store")
		choices = {c["choice_id"]: c for c in self._account_choices()}
		chosen = [a for a in (accounts if isinstance(accounts, (list, tuple)) else [accounts]) if a in choices]
		ids = chosen
		text = str(text or "")[:100000]
		link = str(link or "").strip()[:2000] or None
		tightest = None
		plain = None
		for aid in ids:
			try:
				result = self._make_platform(aid).check(text, link)
			except PlatformError:
				continue
			if plain is None:
				plain = result.get("length", 0)
			if not result.get("max_length"):
				continue
			left = result["max_length"] - result["length"]
			if tightest is None or left < tightest["left"]:
				tightest = {"left": left, "used": result["length"], "max": result["max_length"],
					"platform": choices[aid]["choice_platform_title"], "account": aid}
		if plain is None:
			plain = len(text.strip()) + (len(link) + 1 if link and link not in text else 0)
		return json.dumps({"tightest": tightest, "length": plain, "chosen": bool(chosen)})

	# The published pages take no texts or values from the address: a link from elsewhere must not be able to fill in
	# a post, propose settings or show a message. The _show_ methods build the pages for the form handlers.

	@security.protected(permissions.POST)
	@zpublish
	def manage_compose(self, REQUEST):
		"""Compose tab."""
		return self._show_compose(REQUEST)

	def _show_compose(self, REQUEST, message="", error="", results=(), checks=(), keep=None):
		"""The Compose page. keep: what was entered, shown again after Check or an error. Opened fresh, the tab
		shows the user's saved draft."""
		draft = self._get_draft()
		files = [f for f in draft.get("files", []) if f.get("key") in self._media]
		draft_notice = ""
		if keep is None:
			keep = draft
			draft_notice = self._draft_notice(draft, files)
		queue_note = ""
		last_run = getattr(self, "_last_queue_run", None)
		if not last_run or time.time() - last_run > 3600:
			queue_note = "process_queue has not run in the last hour: posts queued for later are only sent when it runs."
		choices = self._account_choices()
		chosen = keep.get("accounts")
		balances = self.balances([c["choice_id"] for c in choices])
		for choice in choices:
			choice["choice_checked"] = chosen is not None and choice["choice_id"] in chosen
			b = balances.get(choice["choice_id"])
			choice["choice_balance"] = ""
			choice["choice_balance_ok"] = True
			if b is not None:
				choice["choice_balance_ok"] = b["allowed"]
				if b["total"] is None:
					choice["choice_balance"] = "balance not available: posting stopped"
				elif b["allowed"]:
					choice["choice_balance"] = f"balance {b['total']:.2f} {_short(b['currency'], 10)}"
				else:
					choice["choice_balance"] = (f"balance {b['total']:.2f} {_short(b['currency'], 10)}: "
						f"below the minimum of {self._min_balance():.2f}, posting stopped")
		return self._compose_page(
			self, REQUEST,
			account_choices=choices,
			results=list(results),
			checks=list(checks),
			text=keep.get("text", ""),
			link=keep.get("link", ""),
			when=keep.get("when", ""),
			media_urls=keep.get("media_urls", ""),
			media_alt=keep.get("media_alt", ""),
			media_max_mb=self.media_max_mb,
			queue_note=queue_note,
			draft_files=[
				{"df_key": f["key"], "df_name": _short(f["filename"], 100), "df_type": _short(f["content_type"], 60),
					"df_size": f"{f['size'] / 1048576:.1f} MB"}
				for f in files
			],
			draft_saved=show_time(draft["saved_ts"]) if draft.get("saved_ts") else "",
			draft_gen=draft.get("gen") or secrets.token_hex(8),
			draft_notice=draft_notice,
			**self._page_common(REQUEST, message, error),
		)

	def _draft_notice(self, draft, files):
		"""Text announcing a restored draft (what it holds), or "" for an empty one."""
		parts = []
		if draft.get("text", "").strip():
			parts.append(f"text \u201c{_short(draft['text'].strip(), 60)}\u201d")
		if draft.get("link", "").strip():
			parts.append(f"link {_short(draft['link'].strip(), 100)}")
		urls = [line for line in draft.get("media_urls", "").splitlines() if line.strip()]
		if urls:
			parts.append(f"{len(urls)} image or video address{'es' if len(urls) > 1 else ''}")
		if files:
			parts.append(f"{len(files)} attached file{'s' if len(files) > 1 else ''}")
		if not parts:
			return ""
		when = show_time(draft["saved_ts"]) if draft.get("saved_ts") else "earlier"
		return (f"Your unsent draft from {when} is filled in below: {', '.join(parts)}. Check every field before "
			f"posting, or click Discard draft to start empty.")

	manage_main = manage_compose
	security.declareProtected(permissions.POST, "manage_main")

	@security.protected(permissions.POST)
	@zpublish(methods="POST")
	def manage_composeAction(self, REQUEST):
		"""Check, post or queue the composed text."""
		self._form_check(REQUEST)
		form = REQUEST.form
		keep = {
			"text": str(form.get("text", "")),
			"link": str(form.get("link", "")).strip(),
			"when": str(form.get("when", "")).strip(),
			"accounts": [str(a) for a in form.get("accounts", []) if a],
			"media_urls": str(form.get("media_urls", "")),
			"media_alt": str(form.get("media_alt", "")),
		}
		text = keep["text"]
		link = keep["link"] or None
		chosen = keep["accounts"]
		action = form.get("do", "check")
		gen = str(form.get("draft_gen", ""))[:40]
		try:
			files = self._draft_files(form)
		except ValueError as exc:
			self._save_draft(keep, gen=gen)
			return self._show_compose(REQUEST, error=str(exc), keep=keep)
		self._save_draft(keep, files, gen=gen)
		media = self._form_media(keep, files)
		if not chosen:
			return self._show_compose(REQUEST, error="Choose at least one account.", keep=keep)
		try:
			if action == "check":
				checks = [
					{"check_account": aid, "check_ok": c["ok"], "check_length": c["length"],
						"check_max": c["max_length"] or "", "check_warnings": "; ".join(c["warnings"])}
					for aid, c in self.check(text, link, chosen, media=media).items()
				]
				return self._show_compose(REQUEST, checks=checks, keep=keep)
			if action == "post":
				entry = self.post(text, link, chosen, media=media)
				kept = keep
				if any(r["status"] in ("done", "sending", "unknown", "queued") for r in entry["results"].values()):
					self._clear_draft()
					kept = {"accounts": chosen}
				return self._show_compose(
					REQUEST, message=f"Entry {entry['id']}: {entry['status']}.", results=self._result_rows(entry),
					keep=kept)
			if action == "queue":
				when = parse_when(keep["when"]) if keep["when"] else None
				entry_id = self.queue(text, link, chosen, when=when, media=media)
				if self.getEntry(entry_id)["status"] != "dry-run":
					self._clear_draft()
					keep = {"accounts": chosen}
				return self._show_compose(
					REQUEST, message=f"Queued as entry {entry_id}. See the Log tab for the result.",
					results=self._result_rows(self.getEntry(entry_id)), keep=keep)
		except (ValueError, PlatformError) as exc:
			return self._show_compose(REQUEST, error=str(exc), keep=keep)
		return self._show_compose(REQUEST, error="Unknown action.", keep=keep)

	def _draft_files(self, form):
		"""The draft's attached files after this request: those kept (not ticked "remove") plus new uploads.

		A file whose content is already attached is not attached again (choosing the same file after Check,
		or twice in one go, would otherwise post it several times).
		"""
		draft = self._get_draft()
		removed = set(str(k) for k in form.get("remove_files", []))
		files = [f for f in draft.get("files", []) if f["key"] not in removed and f["key"] in self._media]
		uploads = [f for f in form.get("media_files", []) if getattr(f, "filename", "")]
		seen = {f.get("sha256") for f in files}
		for new in self._attach_to_draft(uploads):
			if new.get("sha256") in seen:
				self._media.pop(new["key"], None)
				continue
			seen.add(new.get("sha256"))
			files.append(new)
		return files

	def _form_media(self, keep, files):
		"""Media items of the Compose form: addresses (one per line), then the attached files; alt texts by line."""
		urls = [line.strip() for line in keep["media_urls"].splitlines() if line.strip()]
		alts = [line.strip() for line in keep["media_alt"].splitlines()]
		items = [{"url": url} for url in urls] + [{"stored": f["key"]} for f in files]
		for item, alt in zip(items, alts):
			if alt:
				item["alt"] = alt
		return items or None

	@security.protected(permissions.POST)
	@zpublish(methods="POST")
	def manage_saveDraft(self, REQUEST):
		"""Autosave of the Compose form while typing (text fields and ticked accounts; files stay as attached)."""
		self._form_check(REQUEST)
		form = REQUEST.form
		saved = self._save_draft({
			"text": str(form.get("text", ""))[:100000],
			"link": str(form.get("link", "")).strip()[:2000],
			"when": str(form.get("when", "")).strip()[:40],
			"accounts": [str(a) for a in form.get("accounts", []) if a][:100],
			"media_urls": str(form.get("media_urls", ""))[:20000],
			"media_alt": str(form.get("media_alt", ""))[:20000],
		}, gen=str(form.get("draft_gen", ""))[:40], autosave=True)
		REQUEST.RESPONSE.setHeader("Content-Type", "application/json; charset=utf-8")
		REQUEST.RESPONSE.setHeader("Cache-Control", "no-store")
		if not saved:
			return json.dumps({"saved": "", "stale": True})
		draft = self._get_draft()
		return json.dumps({"saved": show_time(draft["saved_ts"]) if draft.get("saved_ts") else ""})

	@security.protected(permissions.POST)
	@zpublish(methods="POST")
	def manage_discardDraft(self, REQUEST):
		"""Delete the user's draft and its attached files."""
		self._form_check(REQUEST)
		self._clear_draft()
		return self._show_compose(REQUEST, message="Draft discarded.", keep={})

	def _media_rows(self, entry):
		rows = []
		for item in entry.get("media", []):
			size = item.get("size")
			rows.append({
				"md_name": _short(item.get("filename") or item.get("url") or "file", 100),
				"md_url": _safe_url(item.get("url")),
				"md_type": _short(item.get("content_type", ""), 60),
				"md_size": f"{size / 1048576:.1f} MB" if size else "",
				"md_alt": _short(item.get("alt", ""), 300),
			})
		return rows

	def _result_rows(self, entry):
		rows = []
		for aid, r in sorted(entry["results"].items()):
			relays, relay_summary, detail_items = _details(r.get("details"))
			rows.append({
				"r_entry": entry["id"],
				"r_account": aid,
				"r_platform": r.get("platform", ""),
				"r_status": r.get("status", ""),
				"r_url": _safe_url(r.get("url")),
				"r_remote_id": r.get("remote_id", ""),
				"r_error": _short(r.get("error", "")),
				"r_cost": f"{float(r.get('cost') or 0):.3f}" if r.get("cost") else "",
				"r_attempts": r.get("attempts", 0),
				"r_next_try": show_time(r.get("next_ts")) if r.get("status") == "queued" else "",
				"r_payload": _payload_text(r.get("payload")) if r.get("status") == "dry-run" else "",
				"r_relays": relays,
				"r_relay_summary": relay_summary,
				"r_detail_items": detail_items,
			})
		return rows

	# Accounts

	def _account_rows(self):
		rows = []
		for summary in self.accounts():
			aid = summary["id"]
			account = self._accounts[aid]
			cls = registry.get(account.get("platform"))
			row = {
				"account_id": aid,
				"account_title": summary["title"],
				"account_platform": account.get("platform", ""),
				"account_platform_title": cls.title if cls else account.get("platform", ""),
				"account_installed": cls is not None,
				"account_enabled": summary["enabled"],
				"account_default": summary["default"],
				"account_configured": summary["configured"],
				"account_problem": "",
				"account_identify": "",
				"account_profile_url": "",
				"account_fields": [],
				"account_actions": [],
				"account_uses_authorization": bool(cls and cls.uses_authorization),
				"account_connection": "",
				"account_callback_url": self._callback_url(),
				"account_callback_override": False,
			}
			if cls is not None:
				platform = self._make_platform(aid)
				try:
					platform.validate()
				except PlatformError as exc:
					row["account_problem"] = _short(exc)
				row["account_identify"] = _short(platform.identify(), 200)
				row["account_profile_url"] = _safe_url(platform.profile_url())
				secrets_of = self._secrets.get(aid, {})
				for field in cls.fields:
					if field.secret:
						value_text = ""
						is_set = bool(secrets_of.get(field.id))
						hint = _hint(secrets_of.get(field.id))
					else:
						value = account.get("settings", {}).get(field.id, field.default)
						value_text = _display(field, value)
						is_set = value not in (None, "", [], ())
						hint = ""
					row["account_fields"].append({
						"field_id": field.id,
						"field_label": field.label,
						"field_type": field.type,
						"field_secret": field.secret,
						"field_required": field.required,
						"field_advanced": field.advanced,
						"field_help": field.help,
						"field_value": value_text,
						"field_set": is_set,
						"field_hint": hint,
					})
				row["account_actions"] = [{"action_id": a.id, "action_label": a.label} for a in cls.actions]
				row["account_connection"] = _short(platform.connection_status(), 200)
				row["account_callback_url"] = platform.callback_url(self._callback_url())
				row["account_callback_override"] = row["account_callback_url"] != self._callback_url()
			if not row["account_installed"]:
				row["account_status"], row["account_status_class"] = "platform not installed", "text-danger"
			elif row["account_problem"]:
				row["account_status"], row["account_status_class"] = "not ready", "text-danger"
			elif not row["account_enabled"]:
				row["account_status"], row["account_status_class"] = "disabled", "text-muted"
			else:
				row["account_status"], row["account_status_class"] = "ready", "text-success"
			rows.append(row)
		return rows

	def _shown(self, account_id):
		"""The account to open after an action: its id if it (still) exists, else the list."""
		return account_id if account_id in self._accounts else ""

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish
	def manage_accounts(self, REQUEST, connected="", account=None):
		"""Accounts tab: the list of accounts, or one account (account=<id>, or connected=<id> after connecting)."""
		return self._show_accounts(REQUEST, connected=connected, account=account)

	def _show_accounts(self, REQUEST, message="", error="", proposal=None, test_result=None, connected="", account=None):
		"""The Accounts page: the list of accounts, or one account's settings (account=<id>).
		connected: an account id, after returning from the platform (the message is built from the stored
		connection, never from text in the address). After a form, the form's account stays open."""
		selected = ""
		if isinstance(account, str) and account:
			if account in self._accounts:
				selected = account
			else:
				error = error or "Unknown account."
		elif account is None:
			if isinstance(connected, str) and connected in self._accounts:
				selected = connected
			else:
				form_id = REQUEST.form.get("account_id") if REQUEST.get("REQUEST_METHOD") == "POST" else None
				if isinstance(form_id, str) and form_id in self._accounts:
					selected = form_id
		if connected and isinstance(connected, str) and connected in self._tokens and connected in self._accounts:
			try:
				status = self._make_platform(connected).connection_status()
			except PlatformError:
				status = ""
			message = f"{connected}: {status or 'connected'}."
		found, broken = registry.platforms()
		return self._accounts_page(
			self, REQUEST,
			account_rows=self._with_balances([row for row in self._account_rows() if not selected or row["account_id"] == selected], not selected),
			selected_account=selected,
			balance_rows=self._balance_rows([selected]) if selected else [],
			min_balance=f"{self._min_balance():.2f}",
			platform_choices=[{"p_id": pid, "p_title": cls.title} for pid, cls in sorted(found.items())],
			broken_platforms=[{"b_id": pid, "b_error": _short(err)} for pid, err in sorted(broken.items())],
			proposal=proposal,
			test_result=test_result,
			**self._page_common(REQUEST, message, error),
		)

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_addAccount(self, REQUEST, platform="", account_id="", account_title=""):
		"""Add an account."""
		self._form_check(REQUEST)
		account_id = str(account_id).strip()
		cls = registry.get(str(platform))
		if cls is None:
			return self._show_accounts(REQUEST, error="Choose an installed platform.", account="")
		if not ACCOUNT_ID.match(account_id):
			return self._show_accounts(
				REQUEST, error="The account id may use a-z, 0-9, _ and -, start with a letter or digit, at most 40 characters.")
		if account_id in self._accounts:
			return self._show_accounts(REQUEST, error=f"An account {account_id} exists already.", account="")
		settings = {f.id: f.default for f in cls.fields if not f.secret and f.default is not None}
		for key, value in settings.items():
			if isinstance(value, tuple):
				settings[key] = list(value)
		self._set_account(account_id, {
			"platform": cls.id,
			"title": _short(str(account_title).strip() or account_id, 100),
			"enabled": True,
			"default": False,
			"settings": settings,
		})
		self._set_secrets(account_id, {})
		self._forget_tokens(account_id)          # left when an earlier account was removed by a copy from another server
		return self._show_accounts(REQUEST, message=f"Account {account_id} added. Enter its settings below.", account=account_id)

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_editAccount(self, REQUEST, account_id=""):
		"""Save an account's settings. Empty secret fields keep the stored value."""
		self._form_check(REQUEST)
		form = REQUEST.form
		account = self._accounts.get(account_id)
		cls = registry.get(account.get("platform")) if account else None
		if account is None or cls is None:
			return self._show_accounts(REQUEST, error="Unknown account or platform not installed.")
		account = dict(account)
		settings = dict(account.get("settings", {}))
		stored = dict(self._secrets.get(account_id, {}))
		try:
			for field in cls.fields:
				name = f"f_{field.id}"
				if field.secret:
					if form.get(f"clear_{field.id}"):
						stored.pop(field.id, None)
					elif str(form.get(name, "")).strip():
						stored[field.id] = str(form[name]).strip()
				elif field.type == "boolean":
					settings[field.id] = bool(form.get(name))
				elif name in form:
					value = _convert(field, form[name])
					if value is None:
						settings.pop(field.id, None)
					else:
						settings[field.id] = value
		except ValueError as exc:
			return self._show_accounts(REQUEST, error=f"{account_id}: {exc}")
		account["title"] = _short(str(form.get("account_title", "")).strip() or account_id, 100)
		account["enabled"] = bool(form.get("account_enabled"))
		account["default"] = bool(form.get("account_default"))
		account["settings"] = settings
		self._set_account(account_id, account)
		self._set_secrets(account_id, stored)
		problem = ""
		try:
			self._make_platform(account_id).validate()
		except PlatformError as exc:
			problem = f" Still to do: {exc}"
		return self._show_accounts(REQUEST, message=f"Account {account_id} saved.{problem}")

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_deleteAccount(self, REQUEST, account_id="", confirm=""):
		"""Delete an account and its secrets. Its log entries stay."""
		self._form_check(REQUEST)
		if account_id not in self._accounts:
			return self._show_accounts(REQUEST, error="Unknown account.")
		if not confirm:
			return self._show_accounts(REQUEST, error="Tick the confirmation box to delete the account.")
		accounts = dict(self._accounts)
		accounts.pop(account_id)
		self._accounts = accounts
		stored = dict(self._secrets)
		stored.pop(account_id, None)
		self._secrets = stored
		self._forget_tokens(account_id)
		return self._show_accounts(REQUEST, message=f"Account {account_id} deleted.")

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_setAccountsEnabled(self, REQUEST):
		"""Disable or enable the ticked accounts of the Accounts list at once."""
		self._form_check(REQUEST)
		form = REQUEST.form
		action = form.get("bulk_action")
		if action not in ("disable", "enable"):
			return self._show_accounts(REQUEST, error="Unknown action.")
		chosen = [str(a) for a in form.get("accounts", []) if str(a) in self._accounts]
		if not chosen:
			return self._show_accounts(REQUEST, error="Tick at least one account.")
		enabled = action == "enable"
		changed = []
		for account_id in chosen:
			account = dict(self._accounts[account_id])
			if bool(account.get("enabled")) != enabled:
				account["enabled"] = enabled
				self._set_account(account_id, account)
				changed.append(account_id)
		LOG.info("%s %s accounts: %s", self._user(), "enabled" if enabled else "disabled", ", ".join(changed) or "none")
		if not changed:
			return self._show_accounts(REQUEST, message=f"Nothing changed: the ticked accounts were already {action}d.")
		return self._show_accounts(REQUEST, message=f"{action.capitalize()}d: {', '.join(changed)}.")

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_renameAccount(self, REQUEST, account_id="", new_id=""):
		"""Rename an account id, also in its log entries and the accounting."""
		self._form_check(REQUEST)
		new_id = str(new_id).strip()
		if account_id not in self._accounts:
			return self._show_accounts(REQUEST, error="Unknown account.")
		if new_id == account_id:
			return self._show_accounts(REQUEST, message="Nothing changed.")
		if not ACCOUNT_ID.match(new_id):
			return self._show_accounts(
				REQUEST, error="The account id may use a-z, 0-9, _ and -, start with a letter or digit, at most 40 characters.")
		if new_id in self._accounts:
			return self._show_accounts(REQUEST, error=f"An account {new_id} exists already.")
		self._rename_account(account_id, new_id)
		return self._show_accounts(REQUEST, message=(
			f"Account {account_id} renamed to {new_id}, also in the Log and the accounting. "
			f"Code that names {account_id} (accounts=[...]) must be changed."), account=new_id)

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_testAccount(self, REQUEST, account_id=""):
		"""Test an account's connection without posting."""
		self._form_check(REQUEST)
		try:
			platform = self._make_platform(account_id)
			self._fresh_tokens(account_id, platform)
			result = platform.test_connection()
			if isinstance(result.get("tokens"), dict) and platform.uses_authorization:
				self._tokens[account_id] = dict(result["tokens"])
		except NotImplementedError:
			return self._show_accounts(REQUEST, error="This platform has no connection test.")
		except PlatformError as exc:
			return self._show_accounts(REQUEST, error=f"{account_id}: {exc}")
		rows = [{"t_relay": k, "t_result": _short(v, 200)} for k, v in sorted((result.get("relays") or {}).items())]
		return self._show_accounts(REQUEST, test_result={
			"t_account": account_id,
			"t_ok": bool(result.get("ok")),
			"t_message": _short(result.get("message", ""), 500),
			"t_rows": rows,
		})

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_accountAction(self, REQUEST, account_id="", action_id=""):
		"""Run an account action (e.g. import relays) and show its proposal. Saves nothing."""
		self._form_check(REQUEST)
		try:
			platform = self._make_platform(account_id)
			if action_id not in [a.id for a in platform.actions]:
				return self._show_accounts(REQUEST, error="Unknown action.")
			result = platform.run_action(action_id)
		except PlatformError as exc:
			return self._show_accounts(REQUEST, error=f"{account_id}: {exc}")
		fields = {f.id: f for f in platform.fields}
		proposed = []
		for field_id, value in (result.get("proposed") or {}).items():
			field = fields.get(field_id)
			if field is None or field.secret or field.type != "lines":
				continue
			current = self._accounts[account_id].get("settings", {}).get(field_id, field.default) or []
			proposed.append({
				"pr_field": field_id,
				"pr_label": field.label,
				"pr_values": [{"pr_value": _short(v, 200)} for v in value],
				"pr_current": [{"pr_value": _short(v, 200)} for v in current],
			})
		return self._show_accounts(REQUEST, proposal={
			"pr_account": account_id,
			"pr_message": _short(result.get("message", ""), 500),
			"pr_fields": proposed,
			"pr_info": [{"pr_value": _short(v, 200)} for v in result.get("read_only", [])],
		})

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_applyProposal(self, REQUEST, account_id="", field_id="", mode="cancel"):
		"""Apply a proposal shown by manage_accountAction: replace, or add the missing values."""
		self._form_check(REQUEST)
		if mode not in ("replace", "add"):
			return self._show_accounts(REQUEST, message="Nothing changed.")
		account = self._accounts.get(account_id)
		cls = registry.get(account.get("platform")) if account else None
		field = {f.id: f for f in cls.fields}.get(field_id) if cls else None
		if field is None or field.secret or field.type != "lines":
			return self._show_accounts(REQUEST, error="Unknown account or field.")
		values = _convert(field, REQUEST.form.get("values", []))
		account = dict(account)
		settings = dict(account.get("settings", {}))
		if mode == "add":
			current = list(settings.get(field_id, field.default) or [])
			values = current + [v for v in values if v not in current]
		settings[field_id] = values
		account["settings"] = settings
		self._set_account(account_id, account)
		problem = ""
		try:
			self._make_platform(account_id).validate()
		except PlatformError as exc:
			problem = f" Check the settings: {exc}"
		return self._show_accounts(REQUEST, message=f"{field.label} of {account_id} updated.{problem}")

	# Accounts connected in the browser (OAuth 2.0): Connect, the callback, Disconnect

	def _callback_url(self):
		"""The address the platform sends the browser back to; it must be registered at the platform exactly."""
		return self.absolute_url() + "/oauth_callback"

	def _forget_tokens(self, account_id):
		tokens = self._tokens.get(account_id)
		if not tokens:
			return
		account = self._accounts.get(account_id)
		cls = registry.get(account.get("platform")) if account else None
		if cls is not None:
			try:
				self._make_platform(account_id).revoke_tokens()
			except Exception:
				pass
		del self._tokens[account_id]

	def _clean_pending(self):
		limit = time.time() - AUTH_PENDING_MAX
		for state in [s for s, p in self._pending_auth.items() if p["ts"] < limit]:
			del self._pending_auth[state]

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_connectAccount(self, REQUEST, account_id=""):
		"""Start connecting an account: send the browser to the platform's authorization page."""
		self._form_check(REQUEST)
		try:
			platform = self._make_platform(account_id)
			if not platform.uses_authorization:
				return self._show_accounts(REQUEST, error="This platform is not connected in the browser.")
			state = secrets.token_urlsafe(32)
			redirect_uri = platform.callback_url(self._callback_url())
			url, private = platform.start_authorization(redirect_uri, state)
		except PlatformError as exc:
			return self._show_accounts(REQUEST, error=f"{account_id}: {exc}")
		self._clean_pending()
		self._pending_auth[state] = {
			"account": account_id,
			"user": self._user(),
			"ts": time.time(),
			"redirect_uri": redirect_uri,
			"private": private,
		}
		REQUEST.RESPONSE.redirect(url, lock=True)
		return ""

	def _finish_connect(self, REQUEST, code, state, error="", error_description="", to_frameset=False):
		pending = self._pending_auth.get(state) if isinstance(state, str) and state else None
		if pending is None or pending["user"] != self._user() or pending["ts"] < time.time() - AUTH_PENDING_MAX:
			return self._show_accounts(REQUEST, error="This authorization is unknown or expired: click Connect again.")
		del self._pending_auth[state]
		account_id = pending["account"]
		if error:
			return self._show_accounts(REQUEST, error=f"{account_id}: not authorized ({_short(error_description or error, 200)}).", account=self._shown(account_id))
		if not code or not isinstance(code, str):
			return self._show_accounts(REQUEST, error=f"{account_id}: the platform sent no code: click Connect again.", account=self._shown(account_id))
		try:
			platform = self._make_platform(account_id)
			tokens = platform.finish_authorization(code, pending["redirect_uri"], pending["private"])
		except PlatformError as exc:
			return self._show_accounts(REQUEST, error=f"{account_id}: {exc}", account=self._shown(account_id))
		old = self._tokens.get(account_id)
		self._tokens[account_id] = tokens
		if old and old.get("refresh_token") != tokens.get("refresh_token"):
			previous = type(platform)(
				self._accounts[account_id].get("settings", {}),
				self._secrets.get(account_id, {}),
				timeout=self.timeout,
				tokens=old,
			)
			previous.revoke_tokens()
		platform.tokens = tokens
		if to_frameset:
			page = f"{self.absolute_url()}/manage_accounts?connected={quote(account_id)}"
			root = self.getPhysicalRoot()
			if getSecurityManager().checkPermission(view_management_screens, root):
				REQUEST.RESPONSE.redirect(f"{root.absolute_url()}/manage?came_from={quote(page, safe='')}")
			else:
				REQUEST.RESPONSE.redirect(page)
			return ""
		return self._show_accounts(REQUEST, message=f"{account_id}: {platform.connection_status() or 'connected'}.", account=self._shown(account_id))

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods=("GET", "POST"))
	def oauth_callback(self, REQUEST, code="", state="", error="", error_description=""):
		"""The platform sends the browser back here after the owner authorized the app."""
		self._upgrade()
		return self._finish_connect(REQUEST, code, state, error, error_description, to_frameset=True)

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_finishConnect(self, REQUEST, address=""):
		"""Finish connecting from the address the browser showed after authorizing (when it could not come back here)."""
		self._form_check(REQUEST)
		query = parse_qs(urlsplit(str(address).strip()).query)
		return self._finish_connect(
			REQUEST,
			(query.get("code") or [""])[0],
			(query.get("state") or [""])[0],
			(query.get("error") or [""])[0],
			(query.get("error_description") or [""])[0],
		)

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_revealSecret(self, REQUEST, account_id="", field_id=""):
		"""The stored value of one hidden field (eye button on the Accounts tab), as JSON. POST with the form token
		only, never cached; the event log records who looked at which field (never the value)."""
		self._form_check(REQUEST)
		response = REQUEST.RESPONSE
		response.setHeader("Content-Type", "application/json; charset=utf-8")
		response.setHeader("Cache-Control", "no-store")
		response.setHeader("X-Content-Type-Options", "nosniff")
		account = self._accounts.get(account_id) if isinstance(account_id, str) else None
		cls = registry.get(account.get("platform")) if account else None
		field = next((f for f in cls.fields if f.id == field_id and f.secret), None) if cls else None
		value = self._secrets.get(account_id, {}).get(field_id) if field else None
		if not value:
			response.setStatus(404)
			return json.dumps({"error": "no stored value"})
		user = getSecurityManager().getUser().getUserName()
		LOG.info("hidden field %s of account %s shown to %s", field_id, account_id, user)
		return json.dumps({"value": value})

	@security.protected(permissions.MANAGE_ACCOUNTS)
	@zpublish(methods="POST")
	def manage_disconnectAccount(self, REQUEST, account_id=""):
		"""Forget an account's tokens and tell the platform they are no longer used."""
		self._form_check(REQUEST)
		if account_id not in self._accounts:
			return self._show_accounts(REQUEST, error="Unknown account.")
		self._forget_tokens(account_id)
		return self._show_accounts(REQUEST, message=f"{account_id}: disconnected.")

	# Log

	@security.protected(permissions.VIEW_LOG)
	@zpublish
	def manage_log(self, REQUEST):
		"""Log tab."""
		return self._show_log(REQUEST)

	def _show_log(self, REQUEST, message="", error=""):
		"""The Log page; after an action by someone who may not see the log, the Compose or an empty page instead."""
		if not getSecurityManager().checkPermission(permissions.VIEW_LOG, self):
			if getSecurityManager().checkPermission(permissions.POST, self):
				return self._show_compose(REQUEST, message=message, error=error)
			REQUEST.RESPONSE.setHeader("Content-Type", "text/plain; charset=utf-8")
			return message or error
		entries = []
		for entry in self.history(limit=LOG_PAGE_SIZE):
			entries.append({
				"e_id": entry["id"],
				"e_created": show_time(entry.get("created_ts")),
				"e_when": show_time(entry.get("when_ts")),
				"e_user": entry.get("user", ""),
				"e_status": entry["status"],
				"e_text": _short(entry["text"], 500),
				"e_link": _short(entry.get("link", ""), 300),
				"e_media": self._media_rows(entry),
				"e_results": self._result_rows(entry),
				"e_cancellable": any(r["status"] == "queued" for r in entry["results"].values()),
				"e_deletable": not any(r["status"] == "sending" for r in entry["results"].values()),
			})
		return self._log_page(
			self, REQUEST,
			entries=entries,
			can_delete=bool(getSecurityManager().checkPermission(permissions.MANAGE_LOG, self)),
			**self._page_common(REQUEST, message, error),
		)

	@security.protected(permissions.MANAGE_LOG)
	@zpublish(methods="POST")
	def manage_deleteEntry(self, REQUEST, entry_id="", confirm=""):
		"""Delete a log entry. Paid sends stay in the Accounting tab."""
		self._form_check(REQUEST)
		if not confirm:
			return self._show_log(REQUEST, error="Tick the confirmation box to delete the entry.")
		try:
			self.deleteEntry(entry_id)
		except (KeyError, ValueError) as exc:
			return self._show_log(REQUEST, error=f"Not possible: {_short(exc)}")
		return self._show_log(REQUEST, message=f"Entry {_short(entry_id, 30)} deleted.")

	# Accounting

	@security.protected(view_management_screens)
	@zpublish
	def manage_credits(self, REQUEST):
		"""About tab: author, licence (with its full text) and the work this product builds on."""
		return self._credits_page(
			self, REQUEST,
			author=about.AUTHOR,
			copyright=about.COPYRIGHT,
			license_name=about.LICENSE_NAME,
			license_spdx=about.LICENSE_SPDX,
			license_url=about.LICENSE_URL,
			license_text=about.license_text(),
			notices_text=about.notices_text(),
			thanks_rows=[{"t_name": n, "t_for": f} for n, f in about.SPECIAL_THANKS],
			version=about.version_label(),
			credit_rows=[{"c_name": n, "c_what": w, "c_license": l} for n, w, l in about.CREDITS],
			**self._page_common(REQUEST, "", ""),
		)

	def _with_balances(self, rows, ask):
		"""The list's Balance column: the credit left at platforms that have one (asked now), else "n/a"."""
		balances = self.balances([r["account_id"] for r in rows]) if ask and rows else {}
		for row in rows:
			b = balances.get(row["account_id"])
			row["account_balance"] = "n/a"
			row["account_balance_class"] = "text-muted"
			if b is not None:
				if b["total"] is None:
					row["account_balance"] = "not available"
				else:
					row["account_balance"] = f"{b['total']:.2f} {_short(b['currency'], 10)}"
				row["account_balance_class"] = "text-success" if b["allowed"] else "text-danger"
		return rows

	def _balance_rows(self, accounts=None):
		rows = []
		for aid, b in sorted(self.balances(accounts).items()):
			title = self._accounts[aid].get("title", aid)
			rows.append({
				"b_account": _short(f"{title} ({aid})", 140),
				"b_platform": _short(b["platform"], 60),
				"b_total": "" if b["total"] is None else f"{b['total']:.2f}",
				"b_currency": _short(b["currency"], 10),
				"b_parts": [{"bp_label": _short(label, 60), "bp_amount": f"{amount:.2f}"} for label, amount in b["parts"]],
				"b_grants": [
					{"bg_amount": f"{g['amount']:.2f}", "bg_expires": _short(g["expires"][:10].replace("-", "/"), 20)}
					for g in b["grants"]
				],
				"b_allowed": b["allowed"],
				"b_error": _short(b["error"], 300),
			})
		return rows

	@security.protected(permissions.VIEW_LOG)
	@zpublish
	def manage_accounting(self, REQUEST):
		"""Accounting tab: every paid send, totals per account, per month and overall."""
		rows = self.spending()
		per_account = {}
		per_month = {}
		total = 0.0
		unknown = 0.0
		for row in rows:
			cost = float(row["cost"])
			total += cost
			if row["status"] == "unknown":
				unknown += cost
			account = per_account.setdefault(row["account"], {"a_account": row["account"],
				"a_platform": row["platform"], "a_count": 0, "a_total": 0.0})
			account["a_count"] += 1
			account["a_total"] += cost
			month = datetime.fromtimestamp(row["ts"], timezone.utc).strftime("%Y/%m")
			bucket = per_month.setdefault(month, {"m_month": month, "m_count": 0, "m_total": 0.0})
			bucket["m_count"] += 1
			bucket["m_total"] += cost
		for item in per_account.values():
			item["a_total"] = f"{item['a_total']:.3f}"
		for item in per_month.values():
			item["m_total"] = f"{item['m_total']:.3f}"
		return self._accounting_page(
			self, REQUEST,
			ledger_rows=[
				{
					"l_date": show_time(row["ts"]),
					"l_account": row["account"],
					"l_platform": row["platform"],
					"l_text": _short(row["text"], 200),
					"l_link": _short(row["link"], 300),
					"l_url": _safe_url(row["url"]),
					"l_cost": f"{float(row['cost']):.3f}",
					"l_status": row["status"],
					"l_entry": row["entry_id"],
				}
				for row in rows[:LEDGER_PAGE_SIZE]
			],
			ledger_more=max(0, len(rows) - LEDGER_PAGE_SIZE),
			per_account=sorted(per_account.values(), key=lambda a: a["a_account"]),
			per_month=sorted(per_month.values(), key=lambda m: m["m_month"], reverse=True),
			total=f"{total:.3f}",
			total_count=len(rows),
			unknown_total=f"{unknown:.3f}" if unknown else "",
			balance_rows=self._balance_rows(),
			min_balance=f"{self._min_balance():.2f}",
			**self._page_common(REQUEST),
		)

	@security.protected(permissions.POST)
	@zpublish(methods="POST")
	def manage_logAction(self, REQUEST, entry_id="", account="", do="", remote_id=""):
		"""Retry, cancel or mark done from the Log tab."""
		self._form_check(REQUEST)
		try:
			if do == "retry":
				entry = self.retry(entry_id, [account] if account else None)
				return self._show_log(REQUEST, message=f"Entry {entry['id']}: {entry['status']}.")
			if do == "cancel":
				entry = self.cancel(entry_id)
				return self._show_log(REQUEST, message=f"Entry {entry['id']}: {entry['status']}.")
			if do == "markdone":
				entry = self.markDone(entry_id, account, remote_id)
				return self._show_log(REQUEST, message=f"{account} in entry {entry['id']} marked done.")
		except (KeyError, ValueError) as exc:
			return self._show_log(REQUEST, error=f"Not possible: {exc}")
		return self._show_log(REQUEST, error="Unknown action.")


InitializeClass(ZMIMixin)
