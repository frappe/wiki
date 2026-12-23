# Copyright (c) 2026, Frappe and Contributors
# See license.txt

import ast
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


def whitelist_arguments():
	"""Yield the dotted path and the keyword arguments of each `whitelist(...)` decorator in Wiki."""
	app = Path(frappe.get_app_path("wiki"))
	for file in app.rglob("*.py"):
		module = ".".join(file.relative_to(app.parent).with_suffix("").parts).removesuffix(".__init__")
		for node in ast.walk(ast.parse(file.read_text())):
			for decorator in getattr(node, "decorator_list", []):
				if isinstance(decorator, ast.Call) and ast.unparse(decorator.func).endswith("whitelist"):
					yield f"{module}.{node.name}", {kw.arg: kw.value for kw in decorator.keywords}


class TestGuestEndpoints(IntegrationTestCase):
	def test_guest_endpoints_declare_the_expected_methods(self):
		declared = {
			path: set(ast.literal_eval(arguments["methods"])) if "methods" in arguments else None
			for path, arguments in whitelist_arguments()
			if "allow_guest" in arguments
		}

		self.assertEqual(declared, GUEST_ENDPOINTS)

	def test_no_endpoint_passes_rate_limit_directly(self):
		"""Frappe before v15.131.0 and v16.66.0 cannot import a module that does. Use NO_RATE_LIMIT."""
		offenders = [path for path, arguments in whitelist_arguments() if "rate_limit" in arguments]

		self.assertEqual(offenders, [])
