# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import get_system_timezone

from wiki.api import get_user_info
from wiki.api.og_image import cards_supported
from wiki.telemetry import capture, default_properties
from wiki.translation import get_translation_version
from wiki.utils import NO_RATE_LIMIT, get_asset_hash

no_cache = 1
sitemap = 0

ROBOTS_DIRECTIVE = "noindex, nofollow"


def get_context():
	# Frappe v15 has no response_headers; the robots meta tag in wiki-app.html still applies.
	if hasattr(frappe.local, "response_headers"):
		frappe.local.response_headers.set("X-Robots-Tag", ROBOTS_DIRECTIVE)
	csrf_token = frappe.sessions.get_csrf_token()
	frappe.db.commit()  # nosemgrep
	context = frappe._dict()
	context.boot = get_boot()
	context.boot.csrf_token = csrf_token
	if frappe.session.user != "Guest":
		capture("active_site", interval="1d")
	return context


@frappe.whitelist(methods=["POST"], allow_guest=True, **NO_RATE_LIMIT)  # nosemgrep: guest-whitelisted-method
def get_context_for_dev():
	if not frappe.conf.developer_mode:
		frappe.throw(frappe._("This method is only meant for developer mode"))
	return get_boot()


def get_boot():
	return frappe._dict(
		{
			"frappe_version": frappe.__version__,
			"site_name": frappe.local.site,
			"lang": frappe.local.lang,
			"translations_version": get_translation_version(),
			"read_only_mode": frappe.flags.read_only,
			"system_timezone": get_system_timezone(),
			"asset_hashes": get_asset_hashes(),
			"meta_images_supported": cards_supported(),
			"telemetry": default_properties(),
			"user_info": get_user_info(),
			"cloud_settings": get_cloud_settings(),
		}
	)


def get_cloud_settings() -> dict:
	try:
		from frappe.integrations.frappe_providers.cloud_settings import get_boot_context
	except ImportError:  # Cloud Settings shipped after Frappe v15
		return {"enabled": False}
	return get_boot_context()


def get_asset_hashes() -> dict:
	"""Content hashes for the app assets the SPA pulls in at runtime.

	Those are served with far-future `immutable` caching, so a bare URL pins
	whichever copy the browser fetched first — a stale one keeps failing long
	after the fix ships. The SPA appends these hashes so a changed file is
	always a new URL.
	"""
	return {"mermaid_loader": get_asset_hash("public/js/mermaid-loader.js")}
