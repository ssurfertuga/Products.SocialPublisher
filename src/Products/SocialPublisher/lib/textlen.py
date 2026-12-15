"""X's weighted text length (twitter-text configuration v3), close enough to refuse too-long posts early.

Rules: text is NFC-normalised; every URL counts 23; code points in the light ranges count 1 (Latin, Greek,
Cyrillic, Armenian, Hebrew, Arabic, Devanagari… up to U+10FF, plus some punctuation); everything else
counts 2 (CJK, emoji, …); an emoji sequence (with ZWJ, variation selectors, skin tones) counts 2 in total.
X's own count is the authority: a post this module accepts can still be refused, never the other way
round by more than an emoji-sequence edge case.
"""

import re
import unicodedata

MAX_WEIGHTED = 280
URL_LENGTH = 23
LIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
URL = re.compile(
	r"(?:https?://|www\.)[^\s<>\"']+",
	re.IGNORECASE,
)


def _is_light(cp):
	return any(lo <= cp <= hi for lo, hi in LIGHT_RANGES)


def _is_modifier(cp):
	"""Parts of an emoji sequence that add no weight: variation selectors, keycap, skin tones, tags."""
	return cp in (0xFE0E, 0xFE0F, 0x20E3) or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F


def urls(text):
	"""The URLs X will count as links, with trailing punctuation removed."""
	return [m.group(0).rstrip(".,;:!?)]}'\"") for m in URL.finditer(text)]


def weighted_length(text):
	text = unicodedata.normalize("NFC", text or "")
	length = 0
	for url in urls(text):
		length += URL_LENGTH
		text = text.replace(url, "", 1)
	after_zwj = False
	open_flag = False
	for ch in text:
		cp = ord(ch)
		if cp == 0x200D:
			after_zwj = True
			continue
		if _is_modifier(cp):
			continue
		if after_zwj:
			after_zwj = False
			continue
		if 0x1F1E6 <= cp <= 0x1F1FF:
			if open_flag:
				open_flag = False
				continue
			open_flag = True
			length += 2
			continue
		open_flag = False
		length += 1 if _is_light(cp) else 2
	return length
