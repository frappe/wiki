# Copyright (c) 2026, Frappe and Contributors
# See license.txt

import os
from unittest.mock import patch

import frappe

from wiki.api import space_pdf
from wiki.tests import WikiTestCase as IntegrationTestCase
from wiki.tests.factory import WikiFixtures


class TestSpacePdf(IntegrationTestCase):
	def setUp(self):
		self.wiki = WikiFixtures()
		self.addCleanup(self.wiki.destroy_all)
		self.space = self.wiki.space(
			roles=[("Guest", "Read")],
			pages=[
				{"title": "Intro"},
				{"title": "Guide", "children": [{"title": "Setup"}, {"title": "Draft", "is_published": 0}]},
				{"title": "Empty Group", "is_group": 1},
				{"title": "Elsewhere", "is_external_link": 1, "external_url": "https://example.com"},
			],
		)
		self.addCleanup(space_pdf.clear_space_pdfs, self.space.name)
		frappe.local.response = frappe._dict()

	def tearDown(self):
		frappe.set_user("Administrator")

	def page(self, title):
		return frappe.get_doc("Wiki Document", {"title": title, "wiki_space": self.space.name})

	def download(self):
		frappe.local.response = frappe._dict()
		return space_pdf.download_space_pdf(self.space.name)

	def test_outline_follows_the_sidebar(self):
		contents, pages = space_pdf.space_outline(self.space)

		self.assertEqual(
			[(entry["title"], entry["depth"], bool(entry.get("anchor"))) for entry in contents],
			[("Intro", 0, True), ("Guide", 0, False), ("Setup", 1, True)],
		)
		self.assertEqual([page["title"] for page in pages], ["Intro", "Setup"])
		self.assertEqual(pages[1]["trail"], [self.space.space_name, "Guide"])

	def test_print_format_renders_contents_and_every_page(self):
		self.page("Setup").db_set("title", "<b>Setup</b>")
		frappe.clear_cache()
		html = frappe.get_print(
			"Wiki Space", self.space.name, print_format=space_pdf.WIKI_SPACE_PRINT_FORMAT, no_letterhead=1
		)

		self.assertIn(f'href="#page-{self.page("Intro").name}"', html)
		self.assertIn(f'id="page-{self.page("Intro").name}"', html)
		self.assertIn("Content for Intro", html)
		self.assertIn("&lt;b&gt;Setup&lt;/b&gt;", html)
		self.assertNotIn("<b>Setup</b>", html)
		self.assertNotIn("Content for Draft", html)

	def test_fingerprint_moves_with_every_change_the_pdf_shows(self):
		fingerprints = {space_pdf.space_fingerprint(self.space)}

		setup = self.page("Setup")
		setup.content = "Edited"
		setup.save()
		fingerprints.add(space_pdf.space_fingerprint(self.space))

		frappe.db.set_value("Wiki Document", self.page("Intro").name, "content", "Merged")
		fingerprints.add(space_pdf.space_fingerprint(self.space))

		intro = self.page("Intro")
		intro.title = "Introduction"
		intro.save()
		fingerprints.add(space_pdf.space_fingerprint(self.space))

		draft = self.page("Draft")
		draft.is_published = 1
		draft.save()
		fingerprints.add(space_pdf.space_fingerprint(self.space))

		intro = self.page("Introduction")
		intro.sort_order = 99
		intro.save()
		fingerprints.add(space_pdf.space_fingerprint(self.space))

		self.assertEqual(len(fingerprints), 6)

	def test_first_request_queues_a_build_then_serves_the_pdf(self):
		frappe.set_user("Guest")
		with patch.object(space_pdf.frappe, "enqueue") as enqueue:
			self.assertEqual(self.download(), {"status": "building"})
			self.assertEqual(self.download(), {"status": "building"})

		self.assertEqual(frappe.local.response.http_status_code, 202)
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["space"], self.space.name)

		with patch.object(space_pdf, "get_print", return_value=b"%PDF-space%"):
			space_pdf.build_space_pdf(self.space.name)
		self.download()

		self.assertEqual(frappe.local.response.filecontent, b"%PDF-space%")
		self.assertEqual(frappe.local.response.content_type, "application/pdf")
		self.assertEqual(frappe.local.response.filename, f"{self.space.route}.pdf")

	def test_a_new_build_replaces_the_old_file(self):
		with patch.object(space_pdf, "get_print", return_value=b"%PDF-old%"):
			space_pdf.build_space_pdf(self.space.name)
		setup = self.page("Setup")
		setup.content = "Edited"
		setup.save()
		with patch.object(space_pdf, "get_print", return_value=b"%PDF-new%"):
			space_pdf.build_space_pdf(self.space.name)

		self.assertEqual(len(space_pdf._space_files(self.space.name)), 1)
		self.download()
		self.assertEqual(frappe.local.response.filecontent, b"%PDF-new%")

	def test_a_failed_build_stops_the_polling(self):
		with patch.object(space_pdf, "get_print", side_effect=Exception("renderer crashed")):
			space_pdf.build_space_pdf(self.space.name)

		with self.assertRaises(frappe.ValidationError):
			self.download()

	def test_guest_cannot_download_a_private_space(self):
		private = self.wiki.space(pages=[{"title": "Secret"}])
		frappe.set_user("Guest")

		with self.assertRaises(frappe.DoesNotExistError):
			space_pdf.download_space_pdf(private.name)

	def test_download_is_blocked_when_the_space_turns_it_off(self):
		self.space.db_set("allow_pdf_download", 0)
		frappe.clear_document_cache("Wiki Space", self.space.name)

		with self.assertRaises(frappe.PermissionError):
			self.download()

	def test_deleting_the_space_removes_its_pdf(self):
		with patch.object(space_pdf, "get_print", return_value=b"%PDF-space%"):
			space_pdf.build_space_pdf(self.space.name)
		[path] = space_pdf._space_files(self.space.name)

		frappe.delete_doc("Wiki Space", self.space.name, force=True, ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		self.assertFalse(os.path.exists(path))
