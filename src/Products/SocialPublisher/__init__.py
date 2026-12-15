"""Products.SocialPublisher: post from a Zope website to several social platforms."""

from Products.SocialPublisher import permissions


def initialize(context):
	from OFS.interfaces import IObjectClonedEvent
	from zope.component import getGlobalSiteManager

	from Products.SocialPublisher import publisher

	getGlobalSiteManager().registerHandler(publisher.object_cloned, (publisher.SocialPublisher, IObjectClonedEvent))

	context.registerClass(
		publisher.SocialPublisher,
		permission=permissions.ADD,
		constructors=(
			publisher.manage_addSocialPublisherForm,
			publisher.manage_addSocialPublisher,
		),
	)
