# Copyright (c) 2020, Frappe and Contributors
# See license.txt

import frappe
from frappe.utils import get_test_client

from wiki.frappe_wiki.doctype.wiki_document.test_wiki_document import _make_request
from wiki.tests import WikiTestCase as IntegrationTestCase


class TestLegacyWikiPageRoute(IntegrationTestCase):
	def setUp(self):
		self.route = f"legacy-{frappe.generate_hash(length=8)}/orphan"
		page = frappe.new_doc("Wiki Page")
		page.update({"title": "Orphan", "route": self.route, "content": "Old content", "published": 1})
		page.set_new_name()
		# Wiki Page.validate always throws, so the row has to skip it like legacy data does.
		page.db_insert()
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		self.addCleanup(self.delete_page, page.name)

	def delete_page(self, name):
		frappe.db.delete("Wiki Page", name)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def test_published_wiki_page_without_wiki_document_is_not_found(self):
		response = _make_request(get_test_client(), "get", f"/{self.route}")
		self.assertEqual(response.status_code, 404)
