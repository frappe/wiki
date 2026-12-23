# Copyright (c) 2026, Frappe and Contributors
# See license.txt

import re
from pathlib import Path

import frappe

from wiki.tests import WikiTestCase as IntegrationTestCase

GUEST_ENDPOINTS = {
	"wiki.api.get_translations": {"GET"},
	"wiki.api.github.webhook": {"POST"},
	"wiki.api.og_image.og_image": {"GET"},
	"wiki.api.space_pdf.download_space_pdf": {"POST"},
	"wiki.api.wiki_space.get_sync_sha": {"GET"},
	"wiki.frappe_wiki.doctype.wiki_document.search.search": {"GET", "POST"},
	"wiki.frappe_wiki.doctype.wiki_document.wiki_document.download_pdf": {"GET"},
	"wiki.frappe_wiki.doctype.wiki_document.wiki_document.get_page_data": {"GET", "POST"},
	"wiki.wiki.doctype.wiki_feedback.wiki_feedback.submit_feedback": {"POST"},
	"wiki.www.wiki_app.get_context_for_dev": {"POST"},
}


class TestGuestEndpoints(IntegrationTestCase):
	def test_guest_endpoints_accept_only_the_methods_their_callers_use(self):
		for path in GUEST_ENDPOINTS:
			frappe.get_attr(path)

		declared = {
			f"{fn.__module__}.{fn.__qualname__}": set(frappe.allowed_http_methods_for_whitelisted_func[fn])
			# Frappe v16 adds QUERY wherever GET is allowed.
			- {"QUERY"}
			for fn in frappe.guest_methods
			if fn.__module__.startswith("wiki.")
		}

		self.assertEqual(declared, GUEST_ENDPOINTS)

	def test_no_endpoint_passes_rate_limit_directly(self):
		"""Frappe before v15.131.0 and v16.66.0 cannot import a module that does. Use NO_RATE_LIMIT."""
		app = Path(frappe.get_app_path("wiki"))
		offenders = [
			str(path.relative_to(app))
			for path in app.rglob("*.py")
			if re.search(r"^@frappe\.whitelist\([^)]*\brate_limit=", path.read_text(), re.MULTILINE)
		]

		self.assertEqual(offenders, [])
