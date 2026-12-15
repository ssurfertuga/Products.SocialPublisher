"""The package itself: nothing of the machine it was written on."""

import os
import re
import socket
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def files():
	for top in ("src", "tests"):
		for directory, _, names in os.walk(os.path.join(ROOT, top)):
			if "__pycache__" in directory or ".egg-info" in directory:
				continue
			yield from (os.path.join(directory, n) for n in names if not n.endswith((".pyc", "LICENSE.txt", ".csv")))
	yield from (os.path.join(ROOT, n) for n in ("README.md", "CHANGES.md", "DESIGN.md", "pyproject.toml"))


class Package(unittest.TestCase):
	def test_nothing_of_this_machine(self):
		home = os.path.expanduser("~")
		words = [home, socket.getfqdn()] if len(home) > 3 else [socket.getfqdn()]
		private = re.compile(r"\b(10\.\d+|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d+\.\d+\b")
		for path in files():
			with open(path, encoding="utf-8") as stream:
				text = stream.read()
			for word in words:
				self.assertNotIn(word, text, path)
			self.assertNotRegex(text.replace("https://10.0.0.1/a.png", ""), private, path)  # an address the product must refuse


if __name__ == "__main__":
	unittest.main()
