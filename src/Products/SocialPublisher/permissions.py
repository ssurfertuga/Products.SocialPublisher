"""Permissions of Products.SocialPublisher.

The names are stored in the ZODB with every site that changes their role settings:
they never change once released (DESIGN.md, section 3).
"""

from AccessControl.Permission import addPermission

ADD = "Add Social Publisher objects"
POST = "SocialPublisher: Post"
VIEW_LOG = "SocialPublisher: View log"
MANAGE_ACCOUNTS = "SocialPublisher: Manage accounts"
MANAGE_LOG = "SocialPublisher: Manage log"

for _name in (ADD, POST, VIEW_LOG, MANAGE_ACCOUNTS, MANAGE_LOG):
	addPermission(_name, ("Manager",))
