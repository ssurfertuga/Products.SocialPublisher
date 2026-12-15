"""Media for posts: where a file comes from, and reading it safely. Standard library only.

A MediaSource is one image or video of a post. It is either
- "url": a public https:// address; downloaded when a platform needs the bytes (X) and used as it is where
  a link is enough (Nostr). Only public addresses are fetched: no private, loopback or link-local networks.
- "stored": a file stored with the post (ZMI upload or API bytes), read from a ZODB blob.
- "object": a Zope File or Image of the site, read in place; its address is used as public URL when it is
  https:// (that is, when the post is made through the public site).
Files are spooled to disk above 1 MB and read in pieces, so large videos never sit in memory whole.
"""

import hashlib
import http.client
import ipaddress
import mimetypes
import socket
import ssl
import tempfile
import time
from urllib.parse import urljoin
from urllib.parse import urlsplit

SPOOL_MEMORY = 1024 * 1024
READ_SIZE = 256 * 1024
MAX_REDIRECTS = 3
MAX_SECONDS = 300               # a download that takes longer is given up (slow servers must not hold a Zope thread)
ALLOW_PRIVATE = False          # tests only: allow fetching from 127.0.0.1

IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
VIDEO_TYPES = ("video/mp4", "video/quicktime", "video/webm")


class MediaError(ValueError):
	"""A media file that cannot be used (address, size, type). The message is shown to the user."""


def short(text, limit=200):
	return "".join(ch if ch.isprintable() else " " for ch in str(text))[:limit]


def guess_type(name):
	return mimetypes.guess_type(name or "")[0] or "application/octet-stream"


def kind_of(content_type):
	""""image", "gif", "video" or "" for a MIME type."""
	if content_type == "image/gif":
		return "gif"
	if content_type in IMAGE_TYPES:
		return "image"
	if content_type in VIDEO_TYPES:
		return "video"
	return ""


NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def is_public(address):
	"""True for a unicast address on the public internet (also looks at IPv4 addresses inside IPv6 ones)."""
	ip = ipaddress.ip_address(address.split("%", 1)[0])
	if ip.version == 6:
		if ip.ipv4_mapped is not None:
			ip = ip.ipv4_mapped
		elif any(ip in network for network in NAT64):
			ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
		elif ip.sixtofour is not None or ip.teredo is not None or int(ip) >> 32 == 0 or ip.is_site_local:
			return False
	return ip.is_global and not ip.is_multicast and not ip.is_unspecified


def check_public_url(url):
	"""The parts of an https:// URL whose host resolves only to public addresses; MediaError otherwise."""
	return _resolve(url)[0]


def _resolve(url):
	"""(parts, addresses) of a public https:// URL; addresses is empty only in tests (ALLOW_PRIVATE)."""
	try:
		parts = urlsplit(url)
		port = parts.port or 443
	except ValueError:
		raise MediaError(f"the media address is not valid: {short(url, 100)}") from None
	host = parts.hostname or ""
	if parts.scheme != "https" and not (ALLOW_PRIVATE and parts.scheme == "http"):
		raise MediaError(f"the media address must start with https://: {short(url, 100)}")
	if not host:
		raise MediaError(f"the media address has no host: {short(url, 100)}")
	if ALLOW_PRIVATE:
		return parts, []
	try:
		infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
	except (OSError, ValueError) as exc:
		raise MediaError(f"the media host {short(host, 60)} cannot be resolved: {short(exc, 80)}") from None
	addresses = list(dict.fromkeys(info[4][0] for info in infos))
	if not addresses or not all(is_public(address) for address in addresses):
		raise MediaError(f"the media host {short(host, 60)} is not on the public internet")
	return parts, addresses


def open_public(url, timeout):
	"""(parts, connection) for a public https:// URL. The connection goes to the addresses that were checked: the name
	is not looked up again, so a DNS server cannot answer with a private address the second time."""
	parts, addresses = _resolve(url)
	if parts.scheme != "https":
		return parts, http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
	conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=ssl.create_default_context())

	def connect(target, *args, **kwargs):
		error = None
		for address in addresses:
			try:
				return socket.create_connection((address, target[1]), *args, **kwargs)
			except OSError as exc:
				error = exc
		raise error

	if addresses:
		conn._create_connection = connect      # the certificate is still checked against the host's name
	return parts, conn


def read_limited(response, limit, deadline):
	"""Yield the body in pieces, at most limit bytes (then one more piece shows that it is longer)."""
	size = 0
	while size <= limit:
		if time.monotonic() > deadline:
			raise MediaError("the media address answers too slowly")
		chunk = response.read1(READ_SIZE)
		if not chunk:
			return
		size += len(chunk)
		yield chunk


def download(url, max_bytes, timeout=20):
	"""(spooled file at position 0, size, content type, sha256 hex, final url). Public https:// only."""
	deadline = time.monotonic() + MAX_SECONDS
	for _redirect in range(MAX_REDIRECTS + 1):
		parts, conn = open_public(url, timeout)
		path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
		try:
			conn.request("GET", path, headers={"User-Agent": "Products.SocialPublisher", "Accept": "image/*, video/*"})
			response = conn.getresponse()
			if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
				url = urljoin(url, response.getheader("Location"))
				continue
			if response.status != 200:
				raise MediaError(f"the media address answered HTTP {response.status}: {short(url, 100)}")
			length = response.getheader("Content-Length")
			if length and length.isdigit() and int(length) > max_bytes:
				raise MediaError(f"the media file is larger than {max_bytes // (1024 * 1024)} MB")
			content_type = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
			if not content_type or content_type == "application/octet-stream":
				content_type = guess_type(parts.path)
			spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_MEMORY)
			digest = hashlib.sha256()
			size = 0
			for chunk in read_limited(response, max_bytes, deadline):
				size += len(chunk)
				if size > max_bytes:
					spool.close()
					raise MediaError(f"the media file is larger than {max_bytes // (1024 * 1024)} MB")
				digest.update(chunk)
				spool.write(chunk)
			if length and length.isdigit() and size != int(length):
				spool.close()
				raise MediaError("the media file arrived incomplete")
			spool.seek(0)
			return spool, size, content_type, digest.hexdigest(), url
		except MediaError:
			raise
		except (OSError, ValueError, http.client.HTTPException) as exc:
			raise MediaError(f"the media address could not be read: {short(exc, 100)}") from None
		finally:
			conn.close()
	raise MediaError("the media address redirects too often")


def spool_chunks(chunks, max_bytes):
	"""(spooled file at position 0, size, sha256 hex) from an iterable of bytes."""
	spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_MEMORY)
	digest = hashlib.sha256()
	size = 0
	for chunk in chunks:
		size += len(chunk)
		if size > max_bytes:
			spool.close()
			raise MediaError(f"the media file is larger than {max_bytes // (1024 * 1024)} MB")
		digest.update(chunk)
		spool.write(chunk)
	spool.seek(0)
	return spool, size, digest.hexdigest()


class MediaSource:
	"""One media file of a post, as the platforms see it.

	info: {"content_type", "size", "sha256", "filename", "alt", "url"}; size and sha256 may be unknown (None) for
	addresses until fetch() has run. url is the public address, or "" when the file has none (upload needed).
	"""

	def __init__(self, info, reader=None, max_bytes=100 * 1024 * 1024):
		self.info = dict(info)
		if not self.info.get("content_type") and self.info.get("url"):
			self.info["content_type"] = guess_type(urlsplit(self.info["url"]).path)
		self._reader = reader          # callable returning an iterable of bytes (stored files, Zope objects)
		self._spool = None
		self.max_bytes = max_bytes

	@property
	def kind(self):
		return kind_of(self.info.get("content_type", ""))

	@property
	def url(self):
		return self.info.get("url") or ""

	def fetch(self):
		"""Read the file once (download or stored data) and fill in size, type and sha256."""
		if self._spool is not None:
			return
		if self._reader is not None:
			self._spool, size, sha256 = spool_chunks(self._reader(), self.max_bytes)
		else:
			self._spool, size, content_type, sha256, final = download(self.url, self.max_bytes)
			if kind_of(content_type) or not self.info.get("content_type"):
				self.info["content_type"] = content_type
		self.info["size"] = size
		self.info["sha256"] = sha256

	def open(self):
		"""A readable file at position 0 (shared: read it fully before opening again)."""
		self.fetch()
		self._spool.seek(0)
		return self._spool

	def read_all(self):
		return self.open().read()

	def close(self):
		if self._spool is not None:
			self._spool.close()
			self._spool = None


# Conversion to JPEG (Pillow, from buildout; optional)

JPEG_MAX_BYTES = 8 * 1024 * 1024       # Instagram's limit for an image
JPEG_MAX_SIDE = 2160


def can_convert():
	try:
		import PIL.Image  # noqa: F401
	except ImportError:
		return False
	return True


def image_ratio(stream):
	"""Width / height of an image as shown (EXIF orientation applied), or None if Pillow is missing or the image
	cannot be read."""
	try:
		from PIL import Image
	except ImportError:
		return None
	try:
		with Image.open(stream) as image:
			width, height = image.size
			if image.getexif().get(0x0112) in (5, 6, 7, 8):
				width, height = height, width
	except (OSError, ValueError, Image.DecompressionBombError):
		return None
	return width / height if height else None


def _pad_to_ratio(image, ratio):
	"""The image centred on a canvas whose width / height lies within ratio = (min, max); the canvas takes the
	average colour of the image's border, so the bars blend in. Nothing is cut off."""
	from PIL import Image
	from PIL import ImageStat
	width, height = image.size
	low, high = ratio
	if width / height > high:
		size = (width, round(width / high + 0.4999))
	elif width / height < low:
		size = (round(height * low + 0.4999), height)
	else:
		return image
	strips = [image.crop(box) for box in ((0, 0, width, 1), (0, height - 1, width, height), (0, 0, 1, height),
		(width - 1, 0, width, height))]
	totals = [0, 0, 0]
	count = 0
	for strip in strips:
		stat = ImageStat.Stat(strip)
		pixels = strip.size[0] * strip.size[1]
		for channel in range(3):
			totals[channel] += stat.mean[channel] * pixels
		count += pixels
	colour = tuple(round(total / count) for total in totals)
	canvas = Image.new("RGB", size, colour)
	canvas.paste(image, ((size[0] - width) // 2, (size[1] - height) // 2))
	return canvas


def to_jpeg(stream, ratio=None):
	"""JPEG bytes of a PNG, WebP, GIF or JPEG image (first frame; transparency on a light background; EXIF
	orientation applied). ratio = (min, max) width / height: an image outside it is padded (never cropped).
	MediaError if Pillow is missing or the image cannot be read."""
	try:
		from PIL import Image
		from PIL import ImageOps
	except ImportError:
		raise MediaError("images can only be converted to JPEG with Pillow installed") from None
	import io
	try:
		with Image.open(stream) as image:
			image.seek(0)
			image = ImageOps.exif_transpose(image)
			if image.mode in ("RGBA", "LA", "P", "PA"):
				image = image.convert("RGBA")
				background = Image.new("RGB", image.size, (250, 250, 248))
				background.paste(image, mask=image.getchannel("A"))
				image = background
			else:
				image = image.convert("RGB")
			if ratio:
				image = _pad_to_ratio(image, ratio)
			for side in (None, JPEG_MAX_SIDE, 1440, 1080):
				if side and max(image.size) > side:
					image = image.copy()
					image.thumbnail((side, side), Image.Resampling.LANCZOS)
				out = io.BytesIO()
				image.save(out, "JPEG", quality=90, optimize=True)
				if out.tell() <= JPEG_MAX_BYTES:
					return out.getvalue()
	except (OSError, ValueError, Image.DecompressionBombError) as exc:
		raise MediaError(f"the image could not be converted to JPEG: {short(exc, 100)}") from None
	raise MediaError("the image is too large even as a reduced JPEG")


# Temporary public files: what a platform downloads itself (Instagram) while a post is sent.
# Kept in this process only (files in a private temporary folder), so a file is reachable before the request
# that registered it commits, and nothing of it is stored in the ZODB.

import os
import secrets
import threading

_TEMP_LOCK = threading.Lock()
_TEMP_FILES = {}           # key -> (path, content type, size, expires)
_TEMP_DIR = None


def _purge(now):
	for key, (path, _ctype, _size, expires) in list(_TEMP_FILES.items()):
		if expires < now:
			del _TEMP_FILES[key]
			try:
				os.unlink(path)
			except OSError:
				pass


def register_temp(data, content_type, ttl):
	"""Keep data (bytes or a readable stream) for ttl seconds; returns its key."""
	global _TEMP_DIR
	with _TEMP_LOCK:
		now = time.time()
		_purge(now)
		if _TEMP_DIR is None or not os.path.isdir(_TEMP_DIR):
			_TEMP_DIR = tempfile.mkdtemp(prefix="socialpublisher-")
		key = secrets.token_hex(16)
		fd, path = tempfile.mkstemp(dir=_TEMP_DIR)
	size = 0
	with os.fdopen(fd, "wb") as out:
		if isinstance(data, bytes):
			out.write(data)
			size = len(data)
		else:
			while chunk := data.read(READ_SIZE):
				out.write(chunk)
				size += len(chunk)
	with _TEMP_LOCK:
		_TEMP_FILES[key] = (path, content_type, size, time.time() + ttl)
	return key


def get_temp(key):
	"""(path, content type, size) of a registered file that has not expired, or None."""
	with _TEMP_LOCK:
		_purge(time.time())
		found = _TEMP_FILES.get(key)
	return found[:3] if found else None
