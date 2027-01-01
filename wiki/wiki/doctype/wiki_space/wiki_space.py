# Copyright (c) 2023, Frappe and contributors
# For license information, please see license.txt
import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import Case
from frappe.query_builder.functions import Concat, Length, Substring
from frappe.website.utils import clear_cache as clear_website_cache

from wiki.telemetry import capture
from wiki.wiki.markdown import WIKI_LINK_PREFIX

_CHILD_ROW_META_FIELDS = {
	"name",
	"parent",
	"parenttype",
	"parentfield",
	"idx",
	"owner",
	"creation",
	"modified",
	"modified_by",
	"docstatus",
	"doctype",
}


class WikiSpace(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from frappe.website.doctype.top_bar_item.top_bar_item import TopBarItem

		from wiki.wiki.doctype.wiki_group_item.wiki_group_item import WikiGroupItem

		app_switcher_logo: DF.AttachImage | None
		avatar: DF.LongText | None
		avatar_seed: DF.Data | None
		avatar_style: DF.Data | None
		dark_mode_logo: DF.AttachImage | None
		enable_feedback_collection: DF.Check
		favicon: DF.AttachImage | None
		is_published: DF.Check
		last_edited: DF.Datetime | None
		light_mode_logo: DF.AttachImage | None
		meta_title_suffix: DF.Data | None
		navbar_items: DF.Table[TopBarItem]
		root_group: DF.Link | None
		route: DF.Data
		show_in_switcher: DF.Check
		space_color: DF.Data | None
		space_icon: DF.Data | None
		space_name: DF.Data
		switcher_order: DF.Int
		wiki_sidebars: DF.Table[WikiGroupItem]
	# end: auto-generated types

	def before_insert(self):
		self.create_root_group()
		# The root group's stamp runs before this space exists, so it misses.
		self.last_edited = frappe.utils.now()

	def validate(self):
		self.remove_leading_slash_from_route()
		self.validate_git_synced_immutable()

	def after_insert(self):
		capture(
			"space_created",
			visibility="restricted" if self.roles else "public",
			git_synced=bool(self.git_synced),
		)

	def on_update(self):
		# A new space is `space_created`; only a later flip is a publish decision.
		if self.get_doc_before_save() is None or not self.has_value_changed("is_published"):
			return
		capture(
			"space_published" if self.is_published else "space_unpublished",
			documents=self.document_count(),
			age_days=frappe.utils.date_diff(None, self.creation),
		)

	def document_count(self) -> int:
		"""The tree under the root group. `Wiki Document.wiki_space` is a
		denormalization not every document carries, so the nested set is the
		only count that is always right."""
		from frappe.utils.nestedset import get_descendants_of

		if not self.root_group:
			return 0
		return len(get_descendants_of("Wiki Document", self.root_group, ignore_permissions=True))

	def before_print(self, print_settings=None):
		from wiki.api.space_pdf import collect_pdf_pages

		self.pdf_contents, self.pdf_pages = collect_pdf_pages(self)

	def after_rename(self, old_name, new_name, merge=False):
		from wiki.api.space_pdf import clear_space_pdfs

		clear_space_pdfs(old_name)

	def on_trash(self):
		self.delete_linked_content()

	def delete_linked_content(self):
		"""Remove everything that links back to this space so it can be deleted.

		These rows are internal, so they go with one statement per DocType
		instead of a `delete_doc` each, which writes a backup and a feed comment
		and queues a job per row. The page side effects run once for the space.
		"""
		from wiki.api.og_image import clear_cached_cards
		from wiki.api.space_pdf import clear_space_pdfs
		from wiki.frappe_wiki.doctype.wiki_document.wiki_document import (
			WIKI_CONTENT_CACHE_KEY,
			clear_wiki_tree_cache,
			lock_wiki_tree,
		)
		from wiki.frappe_wiki.doctype.wiki_document.wiki_sqlite_search import remove_docs_from_index

		lock_wiki_tree()
		pages = self.get_documents()
		page_names = [page.name for page in pages]
		doc_keys = [page.doc_key for page in pages if page.doc_key]
		ChangeRequest = frappe.qb.DocType("Wiki Change Request")
		Revision = frappe.qb.DocType("Wiki Revision")
		change_requests = (
			frappe.qb.from_(ChangeRequest)
			.select(ChangeRequest.name)
			.where(ChangeRequest.wiki_space == self.name)
		)
		revisions = frappe.qb.from_(Revision).select(Revision.name).where(Revision.wiki_space == self.name)

		# The deleted range stays as a gap in the nested set, which it tolerates.
		delete_rows("Wiki Merge Conflict", "change_request", change_requests)
		delete_rows("Wiki Change Request", "wiki_space", [self.name])
		delete_rows("Wiki Revision Item", "revision", revisions)
		delete_rows("Wiki Revision", "wiki_space", [self.name])
		delete_rows("Wiki Feedback", "wiki_document", page_names)
		delete_rows("Wiki Document", "name", page_names)
		delete_rows("Wiki Git Sync Log", "wiki_space", [self.name])

		def clear_content_cache():
			# v15's RedisWrapper.hdel takes a single field.
			for name in page_names:
				frappe.cache().hdel(WIKI_CONTENT_CACHE_KEY, name)

		clear_wiki_tree_cache(self.name)
		clear_content_cache()
		frappe.db.after_commit.add(clear_content_cache)
		clear_website_cache()
		frappe.db.after_commit.add(clear_website_cache)
		# Files and the search index live outside the transaction, so a rollback must not touch them.
		frappe.db.after_commit.add(lambda: [clear_cached_cards(doc_key) for doc_key in doc_keys])
		frappe.db.after_commit.add(lambda: remove_docs_from_index(page_names))
		frappe.db.after_commit.add(lambda: clear_space_pdfs(self.name))

	def get_documents(self) -> list[dict]:
		"""The tree under the root group, plus any document stamped with this space outside it."""
		WikiDocument = frappe.qb.DocType("Wiki Document")
		in_space = WikiDocument.wiki_space == self.name
		if self.root_group and (
			bounds := frappe.db.get_value("Wiki Document", self.root_group, ["lft", "rgt"])
		):
			in_space |= WikiDocument.lft.between(*bounds)
		return (
			frappe.qb.from_(WikiDocument)
			.select(WikiDocument.name, WikiDocument.doc_key)
			.where(in_space)
			.run(as_dict=True)
		)

	def remove_leading_slash_from_route(self):
		if self.route and self.route.startswith("/"):
			self.route = self.route[1 : len(self.route)]

	def validate_git_synced_immutable(self):
		"""git_synced is a creation-time decision — it cannot be toggled later."""
		if self.is_new():
			return
		previous = frappe.db.get_value("Wiki Space", self.name, "git_synced")
		if previous is not None and int(previous) != int(self.git_synced or 0):
			frappe.throw(_("Git Sync cannot be toggled after a space is created."))

	@frappe.whitelist()
	def sync_now(self) -> dict:
		"""Enqueue a one-way sync from the configured GitHub repo."""
		# A whitelisted doc method only enforces read by default; triggering a
		# sync hits the GitHub API and rewrites the live tree, so gate it on
		# write access to the space (managers / space writers only).
		self.check_permission("write")

		if not self.git_synced:
			frappe.throw(_("This Wiki Space is not git-synced."))

		frappe.enqueue(
			"wiki.wiki.git_sync.sync_space",
			queue="long",
			job_name=f"wiki_git_sync:{self.name}",
			space_name=self.name,
			token=None,
		)
		frappe.db.set_value("Wiki Space", self.name, "last_sync_status", "Pending", update_modified=False)
		return {"status": "queued"}

	def create_root_group(self):
		if not self.root_group:
			root_group = frappe.get_doc(
				{
					"doctype": "Wiki Document",
					"title": f"{self.space_name} [Root Group]",
					"route": f"/{self.route}",
					"is_group": 1,
					"published": 0,
					"content": "[root_group]",
				}
			)
			root_group.insert()
			self.root_group = root_group.name

	@frappe.whitelist()
	def migrate_to_v3(self):
		frappe.only_for("Wiki Manager")
		if not self.root_group:
			self.create_root_group()
			self.save()
			self.reload()

		sidebar = self.wiki_sidebars
		if not sidebar:
			return

		groups, group_order = self._group_sidebar_items(sidebar)

		for sort_order, group_label in enumerate(group_order):
			self._create_group_with_pages(group_label, groups[group_label], sort_order)

	def _group_sidebar_items(self, sidebar):
		"""Group sidebar items by parent_label while maintaining order"""
		groups = {}
		group_order = []
		for item in sorted(sidebar, key=lambda x: x.idx):
			if item.parent_label not in groups:
				groups[item.parent_label] = []
				group_order.append(item.parent_label)
			groups[item.parent_label].append(item)
		return groups, group_order

	def _create_group_with_pages(self, group_label, items, sort_order):
		"""Create or update a group Wiki Document and sync its child page documents."""
		group_route = f"{self.route}/{frappe.scrub(group_label).replace('_', '-')}"
		existing_name = frappe.db.get_value(
			"Wiki Document",
			{
				"route": group_route,
				"is_group": 1,
				"parent_wiki_document": self.root_group,
			},
			"name",
		)
		if existing_name:
			group_doc = frappe.get_doc("Wiki Document", existing_name)
		else:
			group_doc = frappe.new_doc("Wiki Document")

		group_doc.title = group_label
		group_doc.route = group_route
		group_doc.is_group = 1
		group_doc.is_published = 1
		group_doc.content = ""
		group_doc.parent_wiki_document = self.root_group
		group_doc.sort_order = sort_order

		if existing_name:
			group_doc.save(ignore_permissions=True)
		else:
			group_doc.insert(ignore_permissions=True)

		for page_sort_order, item in enumerate(items):
			self._create_page_document(item.wiki_page, group_doc.name, page_sort_order)

	def _create_page_document(self, wiki_page_name, parent_group, sort_order):
		"""Create or update a leaf Wiki Document from a Wiki Page."""
		wiki_page = frappe.get_cached_doc("Wiki Page", wiki_page_name)
		wiki_page._migrate_to_wiki_document(
			parent_wiki_document=parent_group,
			sort_order=sort_order,
		)

	@frappe.whitelist()
	def update_routes(self, new_route: str) -> dict:
		"""Update Wiki Space route and all Wiki Documents under it."""
		frappe.only_for("Wiki Manager")

		from frappe.utils.nestedset import get_descendants_of

		new_route = new_route.strip().strip("/")

		if not new_route:
			frappe.throw(_("Route cannot be empty"))

		old_route = self.route
		if old_route == new_route:
			frappe.throw(_("New route is the same as current route"))

		if not self.root_group:
			frappe.throw(_("This Wiki Space has no root group. Migrate to Version 3 first."))

		# Check for conflicts
		existing = frappe.db.get_value("Wiki Space", {"route": new_route, "name": ("!=", self.name)})
		if existing:
			frappe.throw(_("Route '{0}' is already used by another Wiki Space").format(new_route))

		# Get all documents under this space
		descendants = get_descendants_of("Wiki Document", self.root_group, ignore_permissions=True)
		all_docs = [self.root_group, *list(descendants)]

		# Batch update document routes
		updated_count = self._batch_update_document_routes(all_docs, old_route, new_route)

		# Update space route
		self.route = new_route
		self.save()

		# Document routes were rewritten in one bulk update (no per-doc hooks), so drop
		# the website caches wholesale — stale website_404 entries would otherwise
		# keep serving 404s for the renamed URLs.
		clear_website_cache()
		frappe.db.after_commit.add(clear_website_cache)

		from wiki.frappe_wiki.doctype.wiki_document.wiki_document import clear_wiki_tree_cache

		clear_wiki_tree_cache(self.name)

		return {"updated_count": updated_count}

	def _batch_update_document_routes(self, doc_names: list, old_route: str, new_route: str) -> int:
		"""Move the routes of doc_names from old_route to new_route in one update."""
		if not doc_names:
			return 0

		# Wiki Document strips leading slashes in validate, so routes are always without leading slash.
		# The root group matches old_route exactly; its descendants start with "old_route/".
		WikiDocument = frappe.qb.DocType("Wiki Document")
		new_document_route = (
			Case()
			.when(WikiDocument.route == old_route, new_route)
			.when(
				WikiDocument.route.like(f"{old_route}/%"),
				Concat(
					new_route, Substring(WikiDocument.route, len(old_route) + 1, Length(WikiDocument.route))
				),
			)
			.else_(WikiDocument.route)
		)
		(
			frappe.qb.update(WikiDocument)
			.set(WikiDocument.route, new_document_route)
			.set(WikiDocument.modified, frappe.utils.now())
			.set(WikiDocument.modified_by, frappe.session.user)
			.where(WikiDocument.name.isin(doc_names))
		).run()
		frappe.clear_document_cache("Wiki Document")

		return len(doc_names)

	@frappe.whitelist()
	def clone_wiki_space_in_background(self, new_space_route: str) -> dict:
		frappe.only_for("Wiki Manager")

		new_route = (new_space_route or "").strip().strip("/")
		if not new_route:
			frappe.throw(_("Route cannot be empty"))

		if new_route == self.route:
			frappe.throw(_("New route is the same as current route"))

		existing = frappe.db.get_value("Wiki Space", {"route": new_route}, "name")
		if existing:
			frappe.throw(_("Route '{0}' is already used by another Wiki Space").format(new_route))

		if not self.root_group:
			frappe.throw(_("This Wiki Space has no root group. Migrate to Version 3 first."))

		frappe.enqueue(
			"wiki.wiki.doctype.wiki_space.wiki_space.clone_wiki_space",
			queue="long",
			job_name=f"clone_wiki_space:{self.name}:{new_route}",
			wiki_space=self.name,
			new_space_route=new_route,
			user=frappe.session.user,
		)

		return {"status": "queued", "new_route": new_route}


def clone_wiki_space(wiki_space: str, new_space_route: str, user: str | None = None) -> str:
	if user:
		frappe.set_user(user)  # nosemgrep: frappe-setuser - restoring user context in background job

	space = frappe.get_doc("Wiki Space", wiki_space)
	if not space.root_group:
		frappe.throw(_("This Wiki Space has no root group. Migrate to Version 3 first."))

	new_route = (new_space_route or "").strip().strip("/")
	if not new_route:
		frappe.throw(_("Route cannot be empty"))

	new_space = _create_space_copy(space, new_route)
	_clone_wiki_documents(space, new_space)
	return new_space.name


def _create_space_copy(space: Document, new_route: str) -> Document:
	new_space = frappe.new_doc("Wiki Space")

	for field in space.meta.fields:
		if field.fieldtype in ("Section Break", "Tab Break", "Column Break", "HTML", "Button"):
			continue
		if field.fieldtype == "Table":
			continue
		if field.fieldname in ("route", "root_group", "main_revision"):
			continue
		new_space.set(field.fieldname, space.get(field.fieldname))

	new_space.route = new_route

	for field in space.meta.fields:
		if field.fieldtype != "Table":
			continue
		fieldname = field.fieldname
		new_space.set(fieldname, [])
		for row in space.get(fieldname) or []:
			row_data = row.as_dict()
			for key in _CHILD_ROW_META_FIELDS:
				row_data.pop(key, None)
			new_space.append(fieldname, row_data)

	new_space.insert(ignore_permissions=True)
	return new_space


def _clone_wiki_documents(space: Document, new_space: Document) -> None:
	root = frappe.get_doc("Wiki Document", space.root_group)
	docs = frappe.get_all(
		"Wiki Document",
		fields=[
			"name",
			"doc_key",
			"title",
			"slug",
			"route",
			"is_group",
			"is_tab",
			"tab_icon",
			"is_published",
			"is_external_link",
			"external_url",
			"content",
			"parent_wiki_document",
			"sort_order",
			"lft",
		],
		filters={"lft": (">=", root.lft), "rgt": ("<=", root.rgt)},
		order_by="lft asc",
	)

	old_root = space.root_group
	new_root = new_space.root_group
	name_map = {old_root: new_root}
	# Chosen before the first insert, because a page can link to one that is copied after it.
	new_keys = {doc["doc_key"]: frappe.generate_hash(length=12) for doc in docs if doc["doc_key"]}

	for doc in docs:
		if doc["name"] == old_root:
			continue

		parent_name = name_map.get(doc.get("parent_wiki_document"))
		new_doc = frappe.new_doc("Wiki Document")
		new_doc.doc_key = new_keys.get(doc["doc_key"])
		new_doc.title = doc.get("title")
		new_doc.slug = doc.get("slug")
		new_doc.route = _clone_route(doc.get("route"), space.route, new_space.route)
		new_doc.is_group = doc.get("is_group")
		new_doc.is_tab = doc.get("is_tab")
		new_doc.tab_icon = doc.get("tab_icon")
		new_doc.is_published = doc.get("is_published")
		new_doc.is_external_link = doc.get("is_external_link")
		new_doc.external_url = doc.get("external_url")
		new_doc.content = _retarget_wiki_links(doc.get("content"), new_keys)
		new_doc.parent_wiki_document = parent_name

		new_doc.insert(ignore_permissions=True)

		sort_order = doc.get("sort_order")
		if sort_order is not None:
			frappe.db.set_value(
				"Wiki Document",
				new_doc.name,
				"sort_order",
				sort_order,
				update_modified=False,
			)

		name_map[doc["name"]] = new_doc.name


def _retarget_wiki_links(content: str | None, new_keys: dict[str, str]) -> str | None:
	"""Point internal links at the copied pages, since they only resolve inside their own space."""
	if not content:
		return content
	return re.sub(
		rf"\b{WIKI_LINK_PREFIX}(\w+)",
		lambda match: WIKI_LINK_PREFIX + new_keys.get(match[1], match[1]),
		content,
	)


def _clone_route(route: str, old_base: str, new_base: str):
	if not route or not old_base or not new_base:
		return route

	if route == old_base:
		return new_base

	prefix = f"{old_base}/"
	if route.startswith(prefix):
		return f"{new_base}{route[len(old_base) :]}"

	return route


# The `delete_dynamic_links` targets that delete rows. Wiki rows are never linked
# from Communication or Activity Log, the targets it only unlinks.
REFERENCE_FIELDS = (
	("Communication Link", "link_doctype", "link_name"),
	("Submission Queue", "ref_doctype", "ref_docname"),
	("ToDo", "reference_type", "reference_name"),
	("Email Unsubscribe", "reference_doctype", "reference_name"),
	("DocShare", "share_doctype", "share_name"),
	("Version", "ref_doctype", "docname"),
	("Comment", "reference_doctype", "reference_name"),
	("View Log", "reference_doctype", "reference_name"),
	("Document Follow", "ref_doctype", "ref_docname"),
	("Notification Log", "document_type", "document_name"),
)


def delete_rows(doctype: str, field: str, values) -> None:
	"""Delete the rows whose `field` is in `values`, a list or a subquery, and the
	framework rows that reference them.

	Skips `delete_doc`, so no permission check, hooks, backup or feed comment.
	Names stay in SQL: passing 60k revision item names as parameters took seconds.
	"""
	if isinstance(values, list) and not values:
		return
	table = frappe.qb.DocType(doctype)
	condition = table[field].isin(values)
	names = frappe.qb.from_(table).select(table.name).where(condition)
	for reference_doctype, doctype_field, name_field in REFERENCE_FIELDS:
		reference = frappe.qb.DocType(reference_doctype)
		(
			frappe.qb.from_(reference)
			.delete()
			.where(reference[doctype_field] == doctype)
			.where(reference[name_field].isin(names))
			.run()
		)
	frappe.qb.from_(table).delete().where(condition).run()


def space_name_from_route(route: str) -> str:
	return route.replace("-", " ").replace("/", " ").title()
