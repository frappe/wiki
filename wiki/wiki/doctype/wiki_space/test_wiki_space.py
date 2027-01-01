# Copyright (c) 2026, Frappe and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.modules.patch_handler import PatchType, get_patches_from_app
from frappe.utils.nestedset import get_descendants_of

from wiki.frappe_wiki.doctype.wiki_change_request.wiki_change_request import (
	create_change_request,
	merge_change_request,
	update_cr_page,
)
from wiki.frappe_wiki.doctype.wiki_document.wiki_document import resolve_wiki_links
from wiki.frappe_wiki.doctype.wiki_document.wiki_sqlite_search import WikiSQLiteSearch
from wiki.tests import WikiTestCase as FrappeTestCase
from wiki.tests.factory import WikiFixtureMixin, make_document, make_space, unique_route
from wiki.wiki.doctype.wiki_space.patches import backfill_space_name
from wiki.wiki.doctype.wiki_space.patches.v3 import (
	migrate_orphan_pages_to_wiki_document,
	migrate_to_new_tree_document_structure,
)
from wiki.wiki.doctype.wiki_space.wiki_space import clone_wiki_space, space_name_from_route
from wiki.wiki.markdown import render_markdown


class TestWikiSpaceClone(WikiFixtureMixin, FrappeTestCase):
	TEST_SITE = "wiki.localhost"

	def setUp(self):
		frappe.set_user("Administrator")
		self.space = self.wiki.track_space(
			frappe.get_doc(
				{
					"doctype": "Wiki Space",
					"space_name": f"Clone Source {frappe.generate_hash(length=6)}",
					"route": f"source-space-{frappe.generate_hash(length=6)}",
				}
			).insert()
		)
		self.group_doc = frappe.get_doc(
			{
				"doctype": "Wiki Document",
				"title": "Group A",
				"is_group": 1,
				"parent_wiki_document": self.space.root_group,
			}
		).insert()  # inside the space, so its cascade takes this

		self.page_doc = frappe.get_doc(
			{
				"doctype": "Wiki Document",
				"title": "Page A",
				"parent_wiki_document": self.group_doc.name,
				"content": "Hello from the source space.",
			}
		).insert()

	def test_clone_wiki_space_copies_tree_and_routes(self):
		new_route = f"clone-space-{frappe.generate_hash(length=6)}"
		new_space_name = clone_wiki_space(self.space.name, new_route)
		self.wiki.track_space(new_space_name)
		new_space = frappe.get_doc("Wiki Space", new_space_name)

		self.assertEqual(new_space.route, new_route)
		self.assertNotEqual(new_space.root_group, self.space.root_group)

		new_root = frappe.get_doc("Wiki Document", new_space.root_group)
		self.assertEqual(new_root.route, new_route)

		root_lft, root_rgt = frappe.get_value("Wiki Document", self.space.root_group, ["lft", "rgt"])
		new_root_lft, new_root_rgt = frappe.get_value("Wiki Document", new_space.root_group, ["lft", "rgt"])

		original_docs = frappe.get_all(
			"Wiki Document",
			filters={"lft": (">=", root_lft), "rgt": ("<=", root_rgt)},
			fields=["name"],
		)
		new_docs = frappe.get_all(
			"Wiki Document",
			filters={"lft": (">=", new_root_lft), "rgt": ("<=", new_root_rgt)},
			fields=["name"],
		)
		self.assertEqual(len(original_docs), len(new_docs))

		new_group = frappe.get_all(
			"Wiki Document",
			filters={
				"lft": (">=", new_root.lft),
				"rgt": ("<=", new_root.rgt),
				"title": self.group_doc.title,
				"is_group": 1,
			},
			fields=["name", "slug", "route"],
		)[0]
		new_page = frappe.get_all(
			"Wiki Document",
			filters={
				"lft": (">=", new_root.lft),
				"rgt": ("<=", new_root.rgt),
				"title": self.page_doc.title,
				"is_group": 0,
			},
			fields=["name", "slug", "route", "content", "parent_wiki_document"],
		)[0]

		expected_route = f"{new_route}/{new_group['slug']}/{new_page['slug']}"
		self.assertEqual(new_page["route"], expected_route)
		self.assertEqual(new_page["content"], self.page_doc.content)
		self.assertEqual(new_page["parent_wiki_document"], new_group["name"])

	def test_internal_links_open_the_copied_pages(self):
		page_a = self.page_doc
		page_b = make_document(
			self.group_doc.name,
			title="Page B",
			content=f'<table><tr><td><a href="wiki:{page_a.doc_key}">A</a></td></tr></table>',
		)
		# Page A is copied first, so its link names a page that has no copy yet.
		page_a.content = f"[B](wiki:{page_b.doc_key}) and [gone](wiki:a1b2c3d4e5f6)"
		page_a.is_published = 1
		page_a.save()

		clone = self.wiki.track_space(clone_wiki_space(self.space.name, unique_route("clone-space")))
		for source, target in ((page_a, page_b), (page_b, page_a)):
			copy, copied_target = (
				frappe.get_last_doc("Wiki Document", {"wiki_space": clone, "title": doc.title})
				for doc in (source, target)
			)
			self.assertNotEqual(copy.doc_key, source.doc_key)
			html = resolve_wiki_links(render_markdown(copy.content), clone)
			self.assertIn(f'href="/{copied_target.route}"', html)

			# The source page is left as it was.
			source.reload()
			html = resolve_wiki_links(render_markdown(source.content), self.space.name)
			self.assertIn(f'href="/{target.route}"', html)

	def tearDown(self):
		frappe.db.rollback()


class TestWikiSpaceMigration(WikiFixtureMixin, FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def create_legacy_wiki_page(self, route: str, title: str, content: str, published=1, allow_guest=1):
		page = frappe.get_doc(
			{
				"doctype": "Wiki Page",
				"title": title,
				"route": route,
				"content": content,
				"published": published,
				"allow_guest": allow_guest,
			}
		)
		page.db_insert()
		self.wiki.track("Wiki Page", page)
		return page

	def create_legacy_space(self, route: str, sidebar_rows: list[dict]):
		space = frappe.get_doc(
			{
				"doctype": "Wiki Space",
				"space_name": f"Legacy Space {frappe.generate_hash(length=6)}",
				"route": route,
			}
		)
		for row in sidebar_rows:
			space.append("wiki_sidebars", row)
		return self.wiki.track_space(space.insert())

	def test_migrate_to_v3_is_idempotent_and_resumable(self):
		page_one = self.create_legacy_wiki_page(
			route=f"legacy-page-{frappe.generate_hash(length=6)}",
			title="Legacy Page One",
			content="Page one content",
		)
		page_two = self.create_legacy_wiki_page(
			route=f"legacy-page-{frappe.generate_hash(length=6)}",
			title="Legacy Page Two",
			content="Page two content",
			allow_guest=0,
		)
		space = self.create_legacy_space(
			route=f"space-{frappe.generate_hash(length=6)}",
			sidebar_rows=[
				{"wiki_page": page_one.name, "parent_label": "Getting Started"},
				{"wiki_page": page_two.name, "parent_label": "Getting Started"},
			],
		)

		self.assertEqual(get_descendants_of("Wiki Document", space.root_group, ignore_permissions=True), [])

		space.migrate_to_v3()
		space.reload()

		first_descendants = get_descendants_of("Wiki Document", space.root_group, ignore_permissions=True)
		self.assertEqual(len(first_descendants), 3)

		group_name = frappe.db.get_value(
			"Wiki Document",
			{
				"parent_wiki_document": space.root_group,
				"is_group": 1,
				"route": f"{space.route}/getting-started",
			},
			"name",
		)
		self.assertTrue(group_name)

		page_one_doc = frappe.get_doc(
			"Wiki Document",
			frappe.db.get_value("Wiki Document", {"route": page_one.route, "is_group": 0}, "name"),
		)
		page_two_doc = frappe.get_doc(
			"Wiki Document",
			frappe.db.get_value("Wiki Document", {"route": page_two.route, "is_group": 0}, "name"),
		)
		self.assertEqual(page_one_doc.parent_wiki_document, group_name)
		self.assertEqual(page_one_doc.sort_order, 0)
		self.assertEqual(page_two_doc.parent_wiki_document, group_name)
		self.assertEqual(page_two_doc.sort_order, 1)

		space.migrate_to_v3()
		second_descendants = get_descendants_of("Wiki Document", space.root_group, ignore_permissions=True)

		self.assertEqual(first_descendants, second_descendants)
		self.assertEqual(
			frappe.db.count("Wiki Document", {"route": page_one.route, "is_group": 0}),
			1,
		)
		self.assertEqual(
			frappe.db.count("Wiki Document", {"route": f"{space.route}/getting-started", "is_group": 1}),
			1,
		)

	def test_migrate_to_v3_repairs_partial_migration(self):
		page_one = self.create_legacy_wiki_page(
			route=f"partial-page-{frappe.generate_hash(length=6)}",
			title="Partial Page One",
			content="Fresh content",
		)
		page_two = self.create_legacy_wiki_page(
			route=f"partial-page-{frappe.generate_hash(length=6)}",
			title="Partial Page Two",
			content="Second content",
		)
		space = self.create_legacy_space(
			route=f"partial-space-{frappe.generate_hash(length=6)}",
			sidebar_rows=[
				{"wiki_page": page_one.name, "parent_label": "Docs"},
				{"wiki_page": page_two.name, "parent_label": "Docs"},
			],
		)

		group_doc = frappe.get_doc(
			{
				"doctype": "Wiki Document",
				"title": "Docs",
				"route": f"{space.route}/docs",
				"is_group": 1,
				"is_published": 1,
				"parent_wiki_document": space.root_group,
				"sort_order": 0,
			}
		).insert()
		stale_doc = frappe.get_doc(
			{
				"doctype": "Wiki Document",
				"title": "Stale Title",
				"route": page_one.route,
				"is_group": 0,
				"is_published": 0,
				"content": "stale",
				"parent_wiki_document": group_doc.name,
				"sort_order": 99,
			}
		).insert()

		space.migrate_to_v3()

		stale_doc.reload()
		self.assertEqual(stale_doc.title, page_one.title)
		self.assertEqual(stale_doc.content, page_one.content)
		self.assertEqual(stale_doc.is_published, page_one.published)
		self.assertEqual(stale_doc.sort_order, 0)

		page_two_name = frappe.db.get_value("Wiki Document", {"route": page_two.route, "is_group": 0}, "name")
		self.assertTrue(page_two_name)
		self.assertEqual(frappe.db.count("Wiki Document", {"parent_wiki_document": group_doc.name}), 2)

	def test_v3_patch_migrates_spaces_even_when_root_group_exists(self):
		page = self.create_legacy_wiki_page(
			route=f"patch-page-{frappe.generate_hash(length=6)}",
			title="Patch Page",
			content="Patch content",
		)
		space = self.create_legacy_space(
			route=f"patch-space-{frappe.generate_hash(length=6)}",
			sidebar_rows=[{"wiki_page": page.name, "parent_label": "Guides"}],
		)

		self.assertTrue(space.root_group)
		self.assertEqual(get_descendants_of("Wiki Document", space.root_group, ignore_permissions=True), [])

		before = self.wiki.snapshot_documents()
		migrate_to_new_tree_document_structure.execute()
		self.wiki.track_new(before)

		self.assertEqual(
			frappe.db.count("Wiki Document", {"route": page.route, "is_group": 0}),
			1,
		)
		self.assertEqual(
			frappe.db.count("Wiki Document", {"route": f"{space.route}/guides", "is_group": 1}),
			1,
		)

	def test_v3_patches_migrate_a_v2_space_without_a_name(self):
		page = self.create_legacy_wiki_page(
			route=f"v2-page-{frappe.generate_hash(length=6)}",
			title="V2 Page",
			content="V2 content",
		)
		space = self.create_legacy_space(
			route=f"v2-space-{frappe.generate_hash(length=6)}",
			sidebar_rows=[{"wiki_page": page.name, "parent_label": "Guides"}],
		)
		self.wiki.track_document(space.root_group)
		frappe.db.set_value("Wiki Space", space.name, {"space_name": None, "root_group": None})

		space_patches = {
			backfill_space_name.__name__,
			migrate_to_new_tree_document_structure.__name__,
		}
		before = self.wiki.snapshot_documents()
		for patch_name in get_patches_from_app("wiki", PatchType.post_model_sync):
			if patch_name in space_patches:
				frappe.get_attr(f"{patch_name}.execute")()
		self.wiki.track_new(before)

		self.assertEqual(
			frappe.db.get_value("Wiki Space", space.name, "space_name"),
			space_name_from_route(space.route),
		)
		self.assertEqual(
			frappe.db.count("Wiki Document", {"route": f"{space.route}/guides", "is_group": 1}),
			1,
		)

	def test_orphan_patch_upserts_existing_documents(self):
		page = self.create_legacy_wiki_page(
			route=f"orphan-page-{frappe.generate_hash(length=6)}",
			title="Orphan Page",
			content="Canonical content",
			allow_guest=0,
		)
		existing_doc = self.wiki.track_document(
			frappe.get_doc(
				{
					"doctype": "Wiki Document",
					"title": "Old Title",
					"route": page.route,
					"is_group": 0,
					"is_published": 0,
					"content": "old content",
				}
			).insert()
		)

		before = self.wiki.snapshot_documents()
		migrate_orphan_pages_to_wiki_document.execute()
		self.wiki.track_new(before)

		existing_doc.reload()
		self.assertEqual(existing_doc.title, page.title)
		self.assertEqual(existing_doc.content, page.content)
		self.assertEqual(existing_doc.is_published, page.published)
		self.assertEqual(frappe.db.count("Wiki Document", {"route": page.route, "is_group": 0}), 1)

	def tearDown(self):
		frappe.db.rollback()


class TestWikiSpaceDelete(WikiFixtureMixin, FrappeTestCase):
	def test_delete_leaves_other_spaces_numbering_alone(self):
		"""Shifting every later page per deleted page locked the whole tree, so deletes deadlocked with merges."""
		deleted = make_space(pages=[{"title": "Page A"}, {"title": "Page B"}])
		kept = self.wiki.space(pages=[{"title": "Page C"}])
		before = frappe.db.get_value("Wiki Document", kept.root_group, ["lft", "rgt"])

		frappe.delete_doc("Wiki Space", deleted.name, force=True)

		self.assertFalse(frappe.db.exists("Wiki Document", {"wiki_space": deleted.name}))
		self.assertEqual(frappe.db.get_value("Wiki Document", kept.root_group, ["lft", "rgt"]), before)

	def make_space_with_history(self):
		"""A space with every kind of row that links back to it."""
		space = make_space(pages=[{"title": "Page A", "content": "spacedelete_searchterm"}])
		page = frappe.get_doc("Wiki Document", {"wiki_space": space.name, "title": "Page A"})
		cr = create_change_request(space.name, "Merged CR")
		update_cr_page(cr.name, page.doc_key, {"content": "spacedelete_searchterm v2"})
		frappe.db.set_value("Wiki Change Request", cr.name, "status", "Approved")
		merge_change_request(cr.name)
		cr.add_comment("Comment", "Looks good")
		frappe.get_doc(
			{"doctype": "Wiki Merge Conflict", "change_request": cr.name, "doc_key": page.doc_key}
		).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Wiki Feedback", "wiki_document": page.name, "rating": 1}).insert(
			ignore_permissions=True
		)
		frappe.get_doc({"doctype": "Wiki Git Sync Log", "wiki_space": space.name}).insert(
			ignore_permissions=True
		)
		return space, page, cr

	def test_delete_removes_every_row_linked_to_the_space(self):
		space, page, cr = self.make_space_with_history()
		revisions = frappe.get_all("Wiki Revision", {"wiki_space": space.name}, pluck="name")
		items = frappe.get_all("Wiki Revision Item", {"revision": ("in", revisions)}, pluck="name")
		kept = self.wiki.space(pages=[{"title": "Page C"}])
		kept_counts = self.linked_row_counts(kept.name)

		frappe.delete_doc("Wiki Space", space.name)

		self.assertTrue(revisions and items)
		self.assertEqual(
			self.linked_row_counts(space.name),
			dict.fromkeys(kept_counts, 0),
		)
		self.assertFalse(frappe.db.exists("Wiki Document", {"name": ("in", [space.root_group, page.name])}))
		self.assertFalse(frappe.db.exists("Wiki Revision Item", {"name": ("in", items)}))
		self.assertFalse(frappe.db.exists("Wiki Merge Conflict", {"change_request": cr.name}))
		self.assertFalse(frappe.db.exists("Wiki Feedback", {"wiki_document": page.name}))
		self.assertFalse(frappe.db.exists("Comment", {"reference_name": cr.name, "comment_type": "Comment"}))
		self.assertFalse(
			frappe.db.exists("Version", {"ref_doctype": "Wiki Revision Item", "docname": ("in", items)})
		)
		self.assertEqual(self.linked_row_counts(kept.name), kept_counts)

	def test_delete_writes_no_backup_feed_or_job_per_row(self):
		space, _page, _cr = self.make_space_with_history()
		before = frappe.db.count("Deleted Document"), frappe.db.count("Comment", {"comment_type": "Deleted"})

		with patch("frappe.enqueue") as enqueue:
			frappe.delete_doc("Wiki Space", space.name)

		after = frappe.db.count("Deleted Document"), frappe.db.count("Comment", {"comment_type": "Deleted"})
		# Only the space itself is backed up, logged and unlinked.
		self.assertEqual(after, (before[0] + 1, before[1] + 1))
		self.assertEqual({call.kwargs.get("doctype") for call in enqueue.call_args_list}, {"Wiki Space"})

	def test_delete_drops_pages_from_search_index_after_commit(self):
		space, page, _cr = self.make_space_with_history()
		search = WikiSQLiteSearch()
		if not search.index_exists():
			search.build_index()
		search._index_documents([search.prepare_document(page.reload())])

		frappe.delete_doc("Wiki Space", space.name)
		self.assertGreater(self.index_row_count(search, page.name), 0)

		frappe.db.after_commit.run()
		self.assertEqual(self.index_row_count(search, page.name), 0)

	@staticmethod
	def index_row_count(search, page_name):
		return search.sql(
			"SELECT count(*) AS c FROM search_fts WHERE doc_id = ?",
			(f"Wiki Document:{page_name}",),
			read_only=True,
		)[0]["c"]

	@staticmethod
	def linked_row_counts(space_name):
		return {
			doctype: frappe.db.count(doctype, {"wiki_space": space_name})
			for doctype in ("Wiki Document", "Wiki Revision", "Wiki Change Request", "Wiki Git Sync Log")
		}


class TestSpaceName(WikiFixtureMixin, FrappeTestCase):
	TEST_SITE = "wiki.localhost"

	def test_a_space_needs_a_name(self):
		space = frappe.get_doc({"doctype": "Wiki Space", "route": unique_route("nameless")})
		self.assertRaises(frappe.MandatoryError, space.insert)

	def test_backfill_names_a_nameless_space_from_its_route(self):
		space = self.wiki.track_space(make_space(route=unique_route("team/release-notes")))
		frappe.db.set_value("Wiki Space", space.name, "space_name", "")

		backfill_space_name.execute()

		self.assertEqual(
			frappe.db.get_value("Wiki Space", space.name, "space_name"),
			space_name_from_route(space.route),
		)
		self.assertTrue(space_name_from_route(space.route).startswith("Team Release Notes "))
