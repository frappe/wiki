# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, now_datetime
from frappe.website.utils import cleanup_page_name

from wiki.api.wiki_space import (
	_get_wiki_space_for_document,
	flush_pending_revision_syncs,
	lock_wiki_space,
)
from wiki.frappe_wiki.doctype.wiki_document.wiki_document import (
	lock_wiki_tree,
	rebuild_space_nested_set,
	resolve_wiki_links,
	sanitize_route,
	validate_external_url,
)
from wiki.frappe_wiki.doctype.wiki_revision.wiki_revision import (
	build_tree_order,
	changed_doc_keys,
	content_hash,
	create_overlay_revision,
	create_revision,
	create_revision_from_live_tree,
	ensure_overlay_item,
	ensure_revision_hashes,
	get_blob_content_and_hash,
	get_or_create_content_blob,
	get_revision_item,
	get_revision_item_map,
	mark_hashes_stale,
	recompute_revision_hashes,
)
from wiki.telemetry import capture
from wiki.utils import see_latest_rows_after_lock_wait, user_cards
from wiki.wiki.markdown import render_markdown


class WikiChangeRequest(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		applied_op_ids: DF.JSON | None
		archived_at: DF.Datetime | None
		base_revision: DF.Link
		description: DF.SmallText | None
		head_revision: DF.Link
		merge_revision: DF.Link | None
		merged_at: DF.Datetime | None
		merged_by: DF.Link | None
		operation_version: DF.Int
		outdated: DF.Check
		rejected_at: DF.Datetime | None
		review_comment: DF.SmallText | None
		reviewed_at: DF.Datetime | None
		reviewed_by: DF.Link | None
		status: DF.Literal[
			"Draft", "In Review", "Changes Requested", "Approved", "Rejected", "Merged", "Archived"
		]
		structure_version: DF.Int
		title: DF.Data
		wiki_space: DF.Link
	# end: auto-generated types

	pass


def on_doctype_update():
	# Draft lookup and change-request listings filter by (wiki_space, status);
	# see _find_existing_draft and list_change_requests below.
	frappe.db.add_index("Wiki Change Request", ["wiki_space", "status"])


@frappe.whitelist()
def get_change_request(name: str) -> dict[str, Any]:
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("read")
	return change_request_dict(cr)


def change_request_dict(cr: Document) -> dict[str, Any]:
	"""The change request as a dict, with the reviewer's name so the UI never shows a user ID."""
	data = cr.as_dict()
	if cr.reviewed_by:
		data.reviewed_by_name = user_cards({cr.reviewed_by})[cr.reviewed_by]["full_name"]
	return data


def _can_merge(wiki_space: str | None, user: str | None = None) -> bool:
	"""Whether the current user may merge Change Requests into this space.

	Managers always can; otherwise the user needs Write-level access on the
	owning Wiki Space (an open space falls back to the global Wiki Approver).
	"""
	from wiki.permissions import can_write_space

	return can_write_space(wiki_space, user)


def _assert_space_accepts_contributions(wiki_space: str, user: str | None = None) -> None:
	"""Block a Read-tier user from raising CRs when the space has them turned off.

	Write-tier users (and managers) may always contribute. The caller has already
	verified read access.
	"""
	from wiki.permissions import can_contribute_to_space

	if not can_contribute_to_space(wiki_space, user):
		frappe.throw(
			_("This wiki space is not accepting contributions."),
			frappe.PermissionError,
		)


# Statuses in which the CR head revision may still be mutated by its author.
_EDITABLE_STATUSES = {"Draft", "Changes Requested"}
_REVIEW_STATUSES = {"In Review", "Approved"}


def _assert_status(cr: Document, allowed: set[str]) -> None:
	"""Guard a transition against the CR's current status."""
	if cr.status not in allowed:
		frappe.throw(
			_("This change request is {0} and cannot be changed.").format(cr.status),
			frappe.ValidationError,
		)


def can_edit_in_review(cr: Document, user: str | None = None) -> bool:
	"""Whether the user may change an `In Review` or `Approved` CR without pulling it back.

	The author can, and so can anyone who could merge it.
	"""
	user = user or frappe.session.user
	return cr.status in _REVIEW_STATUSES and (cr.owner == user or _can_merge(cr.wiki_space, user))


def _assert_editable(cr: Document) -> None:
	"""Block any head-revision mutation once the CR has left an editable state.

	Any contributor may edit a `Draft` or `Changes Requested` CR. An `In Review`
	or `Approved` CR stays open to its author and to users who can merge it,
	and an edit sends an `Approved` CR back to `In Review`, so an approval only
	ever covers the content it saw. `Merged` / `Rejected` / `Archived` are frozen.
	"""
	if cr.status in _EDITABLE_STATUSES:
		return
	if not can_edit_in_review(cr):
		frappe.throw(
			_("This change request is {0} and is locked for editing.").format(cr.status),
			frappe.ValidationError,
		)
	if cr.status == "Approved":
		cr.db_set("status", "In Review", update_modified=False)
		frappe.db.delete("Wiki Merge Conflict", {"change_request": cr.name})
		cr.add_comment("Comment", _("Edited after approval. Back in review."))


def _notify_cr_owner(cr: Document, subject: str) -> None:
	"""Ping the CR author about a reviewer decision or merge.

	A realtime event (the custom frontend listens) plus a Notification Log
	entry so the signal survives a page reload. No-op when the actor is the
	author — a self-serve approve & merge shouldn't notify yourself. The
	Notification Log write is best-effort: a notification hiccup must never
	roll back the decision it accompanies.
	"""
	if cr.owner == frappe.session.user:
		return

	frappe.publish_realtime(
		"wiki_change_request_update",
		{"name": cr.name, "status": cr.status, "subject": subject},
		user=cr.owner,
		after_commit=True,
	)

	try:
		notification = frappe.new_doc("Notification Log")
		notification.for_user = cr.owner
		notification.from_user = frappe.session.user
		notification.type = "Alert"
		notification.document_type = "Wiki Change Request"
		notification.document_name = cr.name
		notification.subject = subject
		notification.insert(ignore_permissions=True)
	except Exception:
		frappe.log_error("Failed to create Wiki Change Request notification")


def touch_change_request(name: str) -> None:
	frappe.db.set_value(
		"Wiki Change Request",
		name,
		{"modified": now_datetime(), "modified_by": frappe.session.user},
		update_modified=False,
	)


def _bump_operation_version(cr: Document) -> int:
	"""Increment `operation_version` once per logical mutation.

	Called by both the batch endpoint and every legacy mutating RPC so the
	version is a true monotonic counter for any write to the CR head
	revision. Without this, a client on the per-page RPCs (such as an agent)
	could change state without bumping the version, and a
	subsequent batch with a stale `base_version` would still be accepted —
	silently overwriting the legacy write.

	The caller must hold a row lock on this CR via `_lock_and_load_cr`,
	otherwise two concurrent writers can both read the same in-memory
	`cr.operation_version`, compute the same `+1`, and silently merge.
	"""
	new_version = int(cr.operation_version or 0) + 1
	frappe.db.set_value("Wiki Change Request", cr.name, "operation_version", new_version)
	cr.operation_version = new_version
	return new_version


CLIENT_DOC_KEY_PATTERN = re.compile(r"\A[a-zA-Z0-9]{12,32}\Z")
STRUCTURE_OPERATIONS = {"create_node", "delete_node", "restore_node", "move_node", "reorder_children"}
MAX_APPLIED_OP_IDS = 200
MAX_OP_ID_LENGTH = 64


def _bump_structure_version(cr: Document) -> int:
	"""Count one change to the tree. The caller holds the row lock, and only a locked read is fresh after waiting on it."""
	current = frappe.db.get_value("Wiki Change Request", cr.name, "structure_version", for_update=True)
	new_version = int(current or 0) + 1
	frappe.db.set_value("Wiki Change Request", cr.name, "structure_version", new_version)
	cr.structure_version = new_version
	return new_version


def _lock_and_load_cr(name: str) -> Document:
	"""Load a Change Request and acquire a row-level lock on `operation_version`.

	Every mutating endpoint (batch + legacy RPCs) must load CRs through
	this so concurrent writers serialize at the row level. The lock is
	held until the request transaction commits/rollbacks; without it, two
	in-flight writers can both read the same base version, both pass the
	conflict check, and both `_bump_operation_version` to the same value
	— leaving the counter advanced by 1 instead of 2 and merging two
	clients' state against the same base.
	"""
	see_latest_rows_after_lock_wait()
	locked = frappe.db.get_value("Wiki Change Request", name, "operation_version", for_update=True)
	cr = frappe.get_doc("Wiki Change Request", name)
	# Keep the in-memory view consistent with the locked DB value so
	# `_bump_operation_version` computes from the right base.
	cr.operation_version = int(locked or 0)
	return cr


# --- Internal CR mutation helpers ---------------------------------------------------
#
# These are the single source of truth for mutating items in a CR head revision.
# Both the legacy per-action RPCs and the batch `apply_cr_operations` endpoint go
# through them. Helpers do NOT call `mark_hashes_stale` or `touch_change_request` —
# the caller invokes those once after a logical unit of work so a batch only pays
# that cost a single time.

_CR_ITEM_SCALAR_UPDATE_FIELDS = ("title", "slug", "route", "external_url", "tab_icon")
_CR_ITEM_CHECKBOX_UPDATE_FIELDS = ("is_group", "is_published", "is_external_link", "is_deleted", "is_tab")


def _compute_cr_route(
	cr: Document, parent_key: str | None, slug: str, item_map: dict[str, dict[str, Any]]
) -> str:
	"""Build a route from the wiki space root + ancestor slugs + the item slug.

	The root group's slug is intentionally skipped — the wiki space route already
	covers it.
	"""
	route_parts = [slug]
	current_parent = parent_key
	while current_parent and current_parent in item_map:
		ancestor = item_map[current_parent]
		if not ancestor.get("parent_key"):
			break
		route_parts.insert(0, ancestor.get("slug") or "")
		current_parent = ancestor.get("parent_key")
	space_route = frappe.db.get_value("Wiki Space", cr.wiki_space, "route") or ""
	if space_route:
		route_parts.insert(0, space_route)
	return "/".join(route_parts)


def _serialize_cr_item(cr: Document, doc_key: str, include_content: bool = False) -> dict[str, Any] | None:
	"""Return the canonical CR item payload, or None if the item is missing/deleted.

	Mirrors the shape of `get_cr_page` so the frontend can merge batch responses
	into the same store slots it already populates from individual reads.
	"""
	item = get_revision_item(cr.head_revision, doc_key)
	if not item or item.get("is_deleted"):
		return None

	payload: dict[str, Any] = {
		"doc_key": item.get("doc_key"),
		"title": item.get("title"),
		"slug": item.get("slug"),
		"route": item.get("route") or "",
		"is_group": item.get("is_group"),
		"is_tab": item.get("is_tab"),
		"tab_icon": item.get("tab_icon"),
		"is_published": item.get("is_published"),
		"is_external_link": item.get("is_external_link"),
		"external_url": item.get("external_url"),
		"parent_key": item.get("parent_key"),
		"order_index": item.get("order_index"),
		"document_name": frappe.db.get_value("Wiki Document", {"doc_key": doc_key}, "name") or None,
	}
	if include_content:
		payload["content"], payload["content_hash"] = get_blob_content_and_hash(item.get("content_blob"))
	return payload


def _cr_root_doc_key(cr: Document) -> str | None:
	"""doc_key of the wiki space's root group — the CR-side notion of "top level"."""
	root_group = frappe.db.get_value("Wiki Space", cr.wiki_space, "root_group")
	return frappe.get_value("Wiki Document", root_group, "doc_key") if root_group else None


def _assert_valid_tab(cr: Document, *, parent_key: str | None, is_group: bool) -> None:
	"""Mirror WikiDocument.validate_tab for a node living in a change request.

	Without this a CR could stage a leaf tab or a nested tab and only blow up at
	merge time, when the live-doc validation finally runs — long after the author
	could do anything about it.
	"""
	if not is_group:
		frappe.throw(_("Only a group can be marked as a tab."))
	if parent_key != _cr_root_doc_key(cr):
		frappe.throw(_("Only a top-level group can be marked as a tab. Nested tabs are not supported."))


def _assert_valid_parent(
	cr: Document, item_map: dict[str, dict[str, Any]], parent_key: str | None, doc_key: str | None = None
) -> None:
	"""Keep every node reachable from the space root, or the editing tree loses it."""
	if not parent_key:
		frappe.throw(_("A parent is required. Use root_group from get_cr_tree for a top-level page."))
	if parent_key not in item_map and parent_key != _cr_root_doc_key(cr):
		frappe.throw(_("Parent {0} does not exist in this change request.").format(frappe.bold(parent_key)))

	ancestor, seen = parent_key, set()
	while ancestor and ancestor not in seen:
		if ancestor == doc_key:
			frappe.throw(_("A page cannot be moved under itself or one of its children."))
		seen.add(ancestor)
		ancestor = (item_map.get(ancestor) or {}).get("parent_key")


def _assert_can_manage_tabs(cr: Document) -> None:
	"""Gate tab flag changes at the two CR mutation chokepoints.

	Enforced here rather than per-endpoint so the legacy per-action RPCs and the
	batch `apply_cr_operations` path can't drift apart.
	"""
	from wiki.permissions import assert_can_manage_tabs

	assert_can_manage_tabs(cr.wiki_space)


def _create_cr_item(
	cr: Document,
	*,
	parent_key: str | None,
	title: str,
	slug: str | None = None,
	is_group: bool = False,
	is_published: bool = True,
	content: str = "",
	is_external_link: bool = False,
	external_url: str | None = None,
	order_index: int | None = None,
	route: str | None = None,
	is_tab: bool = False,
	tab_icon: str | None = None,
	doc_key: str | None = None,
) -> str:
	head_revision = cr.head_revision
	item_map = get_revision_item_map(head_revision)
	_assert_valid_parent(cr, item_map, parent_key)
	max_order = max(
		[it.get("order_index") or 0 for it in item_map.values() if it.get("parent_key") == parent_key] or [0]
	)

	validate_external_url(external_url)
	if is_tab:
		_assert_can_manage_tabs(cr)
		_assert_valid_tab(cr, parent_key=parent_key, is_group=is_group)

	item = frappe.new_doc("Wiki Revision Item")
	item.revision = head_revision
	item.doc_key = doc_key or frappe.generate_hash(length=12)
	item.title = title
	item.slug = slug or cleanup_page_name(title)
	item.is_group = 1 if is_group else 0
	item.is_tab = 1 if is_tab else 0
	item.tab_icon = tab_icon
	item.is_published = 1 if is_published else 0
	item.is_external_link = 1 if is_external_link else 0
	item.external_url = external_url
	item.parent_key = parent_key
	item.order_index = order_index if order_index is not None else max_order + 1
	item.content_blob = get_or_create_content_blob(content or "")
	item.is_deleted = 0
	# An author-supplied route always wins, but is never trusted verbatim.
	item.route = sanitize_route(route) if route else _compute_cr_route(cr, parent_key, item.slug, item_map)
	item.insert(ignore_permissions=True)
	return item.doc_key


def _update_cr_item(
	cr: Document,
	doc_key: str,
	fields: dict[str, Any],
) -> str:
	item_name = ensure_overlay_item(cr.head_revision, doc_key)
	if not item_name:
		frappe.throw(_("Document not found in change request"))

	# Only gate operations that actually touch the tab flags — editing a tab
	# group's own content stays open to ordinary contributors.
	if "is_tab" in fields or "tab_icon" in fields:
		_assert_can_manage_tabs(cr)

	item = frappe.get_doc("Wiki Revision Item", item_name)
	updates = {
		field: fields[field] for field in _CR_ITEM_SCALAR_UPDATE_FIELDS if fields.get(field) is not None
	}
	if updates.get("route"):
		updates["route"] = sanitize_route(updates["route"])
	validate_external_url(updates.get("external_url"))
	updates.update(
		{
			field: int(bool(fields[field]))
			for field in _CR_ITEM_CHECKBOX_UPDATE_FIELDS
			if fields.get(field) is not None
		}
	)
	if fields.get("content") is not None:
		updates["content_blob"] = get_or_create_content_blob(fields["content"])
	item.update(updates)

	# Re-check against the post-update item rather than the incoming fields: one
	# call can flip is_tab and is_group together, and clearing is_group on an
	# existing tab has to be rejected just as hard as setting is_tab on a leaf.
	if item.is_tab:
		_assert_valid_tab(cr, parent_key=item.parent_key, is_group=bool(item.is_group))

	# A route is never recomputed from a renamed title: the author picks the URL
	# when the page is created and owns it from then on. Moving it is an explicit
	# `route` edit, never a side effect of renaming.

	item.save(ignore_permissions=True)
	return item.doc_key


def _set_cr_item_deleted(cr: Document, doc_key: str, is_deleted: bool) -> list[str]:
	"""Flag (or unflag) doc_key and everything under it as deleted in the overlay.

	Restoring walks the same subtree, so a child deleted on its own before its
	parent comes back with the parent. That is the behaviour the tree shows: the
	subtree went away as one row, it returns as one row.
	"""
	item_name = ensure_overlay_item(cr.head_revision, doc_key)
	if not item_name:
		frappe.throw(_("Document not found in change request"))

	flag = 1 if is_deleted else 0
	item = frappe.get_doc("Wiki Revision Item", item_name)
	item.is_deleted = flag
	item.save(ignore_permissions=True)

	affected = [doc_key]
	effective_items = get_revision_item_map(cr.head_revision)
	children: dict[str | None, list[str]] = {}
	for key, item_data in effective_items.items():
		children.setdefault(item_data.get("parent_key"), []).append(key)

	to_visit = [doc_key]
	seen = {doc_key}
	while to_visit:
		current = to_visit.pop()
		for child_key in children.get(current, []):
			if child_key in seen:
				continue
			seen.add(child_key)
			child_item_name = ensure_overlay_item(cr.head_revision, child_key)
			if child_item_name:
				frappe.db.set_value("Wiki Revision Item", child_item_name, "is_deleted", flag)
				affected.append(child_key)
			to_visit.append(child_key)
	return affected


def _move_cr_item(
	cr: Document,
	doc_key: str,
	parent_key: str | None,
	order_index: int | None = None,
) -> str:
	item_name = ensure_overlay_item(cr.head_revision, doc_key)
	if not item_name:
		frappe.throw(_("Document not found in change request"))

	item = frappe.get_doc("Wiki Revision Item", item_name)
	_assert_valid_parent(cr, get_revision_item_map(cr.head_revision), parent_key, doc_key)
	if item.is_tab and parent_key != _cr_root_doc_key(cr):
		frappe.throw(_("A tab must stay at the top level. Remove the tab flag first to move it."))

	item.parent_key = parent_key
	if order_index is not None:
		item.order_index = order_index
	item.save(ignore_permissions=True)
	return item.doc_key


def _reorder_cr_children(cr: Document, parent_key: str | None, ordered_doc_keys: list[str]) -> list[str]:
	affected: list[str] = []
	for index, doc_key in enumerate(ordered_doc_keys):
		item_name = ensure_overlay_item(cr.head_revision, doc_key)
		if not item_name:
			continue
		actual_parent = frappe.db.get_value("Wiki Revision Item", item_name, "parent_key")
		if actual_parent != parent_key:
			continue
		frappe.db.set_value("Wiki Revision Item", item_name, "order_index", index)
		affected.append(doc_key)
	return affected


def has_revision_changes(base_revision: str | None, head_revision: str | None) -> bool:
	if not base_revision or not head_revision:
		return False
	ensure_revision_hashes(base_revision)
	ensure_revision_hashes(head_revision)
	base_hash = (
		frappe.get_value(
			"Wiki Revision",
			base_revision,
			["tree_hash", "content_hash"],
			as_dict=True,
		)
		or {}
	)
	head_hash = (
		frappe.get_value(
			"Wiki Revision",
			head_revision,
			["tree_hash", "content_hash"],
			as_dict=True,
		)
		or {}
	)
	return bool(
		base_hash.get("tree_hash") != head_hash.get("tree_hash")
		or base_hash.get("content_hash") != head_hash.get("content_hash")
	)


@frappe.whitelist()
def get_or_create_draft_change_request(wiki_space: str, title: str | None = None) -> dict[str, Any]:
	from wiki.permissions import assert_space_writable, can_read_space

	if not can_read_space(wiki_space):
		frappe.throw(_("You do not have access to this wiki space."), frappe.PermissionError)

	_assert_space_accepts_contributions(wiki_space)
	assert_space_writable(wiki_space)

	flush_pending_revision_syncs()

	cr = _find_existing_draft(wiki_space)
	if cr and _is_outdated(cr):
		frappe.db.set_value("Wiki Change Request", cr.name, "outdated", 1)
		if not has_revision_changes(cr.base_revision, cr.head_revision):
			_archive_stale_draft(cr)
			cr = None
	if cr:
		return change_request_dict(cr)

	space = frappe.get_doc("Wiki Space", wiki_space)
	default_title = title or f"Draft Changes - {space.space_name}"
	return create_change_request(wiki_space, default_title).as_dict()


def get_editable_change_request(wiki_space: str, change_request: str | None = None) -> dict[str, Any] | None:
	"""The user's Draft or Changes Requested change request in the space, without writing anything.

	`change_request` names one the user is editing: In Review, Approved, or their own sent back
	with Changes Requested. It wins when they may still edit it. A stale empty draft is skipped
	rather than archived, so the user lands in read mode.
	"""
	if change_request and frappe.db.exists("Wiki Change Request", change_request):
		cr = frappe.get_doc("Wiki Change Request", change_request)
		is_own_returned = cr.status == "Changes Requested" and cr.owner == frappe.session.user
		if (
			cr.wiki_space == wiki_space
			and (is_own_returned or can_edit_in_review(cr))
			and cr.has_permission("write")
		):
			return change_request_dict(cr)

	cr = _find_existing_draft(wiki_space)
	if not cr or _is_stale_empty_draft(cr):
		return None
	return change_request_dict(cr)


def _find_existing_draft(wiki_space: str) -> Document | None:
	"""Find user's most relevant draft: prefer one with actual changes."""
	existing = frappe.get_all(
		"Wiki Change Request",
		filters={
			"wiki_space": wiki_space,
			"status": ("in", ["Draft", "Changes Requested"]),
			"owner": frappe.session.user,
		},
		fields=["name", "base_revision", "head_revision", "modified"],
		order_by="modified desc",
	)
	if not existing:
		return None

	selected = None
	for row in existing:
		if has_revision_changes(row.get("base_revision"), row.get("head_revision")):
			selected = row
			break
	if not selected:
		selected = existing[0]

	cr = frappe.get_doc("Wiki Change Request", selected["name"])
	cr.check_permission("read")
	return cr


def _is_outdated(cr: Document) -> bool:
	main_revision = frappe.get_value("Wiki Space", cr.wiki_space, "main_revision")
	return bool(main_revision and cr.base_revision and cr.base_revision != main_revision)


def _is_stale_empty_draft(cr: Document) -> bool:
	return _is_outdated(cr) and not has_revision_changes(cr.base_revision, cr.head_revision)


def _archive_stale_draft(cr: Document) -> None:
	"""Archive a stale empty draft."""
	frappe.db.set_value(
		"Wiki Change Request",
		cr.name,
		{"status": "Archived", "archived_at": now_datetime()},
	)


@frappe.whitelist()
def list_change_requests(wiki_space: str, status: str | None = None) -> list[dict[str, Any]]:
	filters: dict[str, Any] = {"wiki_space": wiki_space}
	if status:
		filters["status"] = status
	return frappe.get_list(
		"Wiki Change Request",
		filters=filters,
		fields=[
			"name",
			"title",
			"wiki_space",
			"status",
			"description",
			"base_revision",
			"head_revision",
			"merge_revision",
			"outdated",
			"modified",
			"merged_at",
			"merged_by",
			"archived_at",
			"owner",
		],
		order_by="modified desc",
	)


_SUBMITTED_STATUSES = ("In Review", "Changes Requested", "Approved")


@frappe.whitelist(methods=["GET"])
def list_open_change_requests(wiki_space: str) -> list[dict[str, Any]]:
	"""Everyone's submitted change requests in the space plus the user's own draft, with the pages each changes.

	Other users' drafts stay out: a draft is unfinished work.
	"""
	from wiki.permissions import can_read_space

	if not can_read_space(wiki_space):
		frappe.throw(_("You do not have access to this wiki space."), frappe.PermissionError)

	fields = ["name", "title", "status", "owner", "modified", "base_revision", "head_revision"]
	rows = frappe.get_list(
		"Wiki Change Request",
		filters={"wiki_space": wiki_space, "status": ("in", _SUBMITTED_STATUSES)},
		fields=fields,
	)
	draft = get_editable_change_request(wiki_space)
	if draft and draft.status == "Draft":
		rows.append(frappe._dict({field: draft.get(field) for field in fields}))

	users = user_cards({row.owner for row in rows})
	for row in rows:
		changes = _diff_revision_items(
			get_revision_item_map(row.pop("base_revision")),
			get_revision_item_map(row.pop("head_revision")),
		)
		row.changed_doc_keys = [change["doc_key"] for change in changes]
		row.owner_name = users[row.owner]["full_name"]
		row.owner_image = users[row.owner]["image"]
	return sorted(rows, key=lambda row: row.modified, reverse=True)


# One row shape for every tab of the Change Requests page; the space fields draw each group header.
_FEED_FIELDS = [
	"name",
	"title",
	"status",
	"owner",
	"modified",
	"_assign",
	"archived_at",
	"merged_at",
	"wiki_space",
	"wiki_space.space_name",
	"wiki_space.space_icon",
	"wiki_space.space_color",
	"wiki_space.avatar",
	"wiki_space.app_switcher_logo",
]


@frappe.whitelist()
def list_change_request_feed(
	filters: dict[str, Any] | None = None, start: int = 0, limit: int = 25
) -> list[dict[str, Any]]:
	"""One page of the Change Requests page's list, with the owner's name and the assignees."""
	from frappe.desk.reportview import validate_args

	args = frappe._dict(
		doctype="Wiki Change Request",
		fields=list(_FEED_FIELDS),
		filters=filters,
		order_by="modified desc",
		start=cint(start),
		page_length=cint(limit),
	)
	# The checks frappe.client.get_list runs on client filters.
	validate_args(args)
	rows = frappe.get_list(**args)
	assigned = {row.name: _assigned_users(row.pop("_assign")) for row in rows}
	users = user_cards({row.owner for row in rows}.union(*assigned.values()))
	for row in rows:
		row.owner_name = users[row.owner]["full_name"]
		row.assignees = [{"name": user, **users[user]} for user in assigned[row.name]]
	return rows


def _assigned_users(assign: str | None) -> list[str]:
	try:
		users = frappe.parse_json(assign or "[]")
	except ValueError:
		return []
	return [user for user in users if user and isinstance(user, str)] if isinstance(users, list) else []


@frappe.whitelist()
def update_change_request(name: str, title: str | None = None, description: str | None = None) -> None:
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("write")
	if title is not None:
		cr.title = title
	if description is not None:
		cr.description = description
	cr.save()


@frappe.whitelist()
def archive_change_request(name: str) -> None:
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("write")
	cr.status = "Archived"
	cr.archived_at = now_datetime()
	cr.save()


@frappe.whitelist()
def get_cr_tree(name: str) -> dict[str, Any]:
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("read")

	root_group = frappe.db.get_value("Wiki Space", cr.wiki_space, "root_group")
	operation_version = int(cr.operation_version or 0)
	if not root_group:
		return {
			"children": [],
			"root_group": None,
			"operation_version": operation_version,
			"structure_version": int(cr.structure_version or 0),
		}

	root_key = frappe.get_value("Wiki Document", root_group, "doc_key")
	effective_items = get_revision_item_map(cr.head_revision)

	base_items = get_revision_item_map(cr.base_revision) if cr.base_revision else {}

	doc_map: dict[str, dict[str, Any]] = {}
	for item in effective_items.values():
		is_deleted = bool(item.get("is_deleted"))
		if is_deleted:
			base_item = base_items.get(item["doc_key"])
			if not base_item or base_item.get("is_deleted"):
				continue
		doc_map[item["doc_key"]] = {
			"doc_key": item.get("doc_key"),
			"document_name": None,
			"route": item.get("route"),
			"title": item.get("title"),
			"slug": item.get("slug"),
			"is_group": item.get("is_group"),
			"is_tab": item.get("is_tab"),
			"tab_icon": item.get("tab_icon"),
			"is_published": item.get("is_published"),
			"is_external_link": item.get("is_external_link"),
			"external_url": item.get("external_url"),
			"parent_key": item.get("parent_key"),
			"order_index": item.get("order_index") or 0,
			"label": item.get("title"),
			"is_deleted": is_deleted,
			"children": [],
		}

	for node in doc_map.values():
		parent_key = node.get("parent_key")
		if parent_key and parent_key in doc_map:
			doc_map[parent_key]["children"].append(node)

	doc_names = frappe.get_all(
		"Wiki Document",
		fields=["name", "doc_key", "route"],
		filters={"doc_key": ("in", list(doc_map.keys()))},
	)
	doc_name_map = {row["doc_key"]: row for row in doc_names}
	for node in doc_map.values():
		mapped = doc_name_map.get(node["doc_key"])
		if mapped:
			node["document_name"] = mapped.get("name")
			node["route"] = mapped.get("route")

	change_map = {
		change.get("doc_key"): change.get("change_type")
		for change in _diff_revision_items(base_items, effective_items)
		if change.get("doc_key")
	}
	if change_map:
		for node in doc_map.values():
			change_type = change_map.get(node.get("doc_key"))
			if change_type:
				node["_changeType"] = change_type

	def sort_children(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
		nodes.sort(key=lambda n: (n.get("order_index") or 0, n.get("title") or ""))
		for node in nodes:
			children = node.get("children") or []
			node["children"] = sort_children(children)
		return nodes

	if root_key and root_key in doc_map:
		children = sort_children(doc_map[root_key]["children"])
	else:
		parentless = [
			node
			for node in doc_map.values()
			if not node.get("parent_key") or node.get("parent_key") not in doc_map
		]
		# A revision always carries the space's root group as its one parentless
		# node — every genuine top-level page is parented to it. The key recorded
		# in the revision can disagree with the one on the Wiki Document (a
		# restored root group gets a fresh doc_key), and the lookup above then
		# misses; recognise the root by that shape instead of returning it as a
		# row inside its own tree.
		if len(parentless) == 1 and parentless[0].get("is_group"):
			children = sort_children(parentless[0]["children"])
		else:
			children = sort_children(parentless)

	return {
		"children": children,
		"root_group": root_key,
		"operation_version": operation_version,
		"structure_version": int(cr.structure_version or 0),
	}


@frappe.whitelist()
def get_cr_page(name: str, doc_key: str) -> dict[str, Any]:
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("read")

	item = get_revision_item(cr.head_revision, doc_key)
	if not item or item.get("is_deleted"):
		frappe.throw(_("Document not found in change request"))

	content, hash_value = get_blob_content_and_hash(item.get("content_blob"))

	doc_name = frappe.db.get_value("Wiki Document", {"doc_key": doc_key}, "name")
	return {
		"doc_key": item.get("doc_key"),
		"title": item.get("title"),
		"slug": item.get("slug"),
		"route": item.get("route") or "",
		"is_group": item.get("is_group"),
		"is_tab": item.get("is_tab"),
		"tab_icon": item.get("tab_icon"),
		"is_published": item.get("is_published"),
		"is_external_link": item.get("is_external_link"),
		"external_url": item.get("external_url"),
		"parent_key": item.get("parent_key"),
		"order_index": item.get("order_index"),
		"document_name": doc_name or None,
		"content": content,
		"content_hash": hash_value,
	}


@frappe.whitelist()
def create_change_request(wiki_space: str, title: str, description: str | None = None) -> Document:
	from wiki.permissions import assert_space_writable, can_read_space

	if not can_read_space(wiki_space):
		frappe.throw(_("You do not have access to this wiki space."), frappe.PermissionError)

	_assert_space_accepts_contributions(wiki_space)
	assert_space_writable(wiki_space)

	flush_pending_revision_syncs()

	space = frappe.get_doc("Wiki Space", wiki_space)
	if not space.main_revision:
		main_revision = create_revision_from_live_tree(wiki_space, message="Initial main")
		frappe.db.set_value("Wiki Space", wiki_space, "main_revision", main_revision.name)
		space.main_revision = main_revision.name

	base_revision = space.main_revision
	head_revision = create_overlay_revision(base_revision, is_working=1)

	cr = frappe.new_doc("Wiki Change Request")
	cr.title = title
	cr.wiki_space = wiki_space
	cr.status = "Draft"
	cr.description = description
	cr.base_revision = base_revision
	cr.head_revision = head_revision.name
	cr.insert()

	frappe.db.set_value("Wiki Revision", head_revision.name, "change_request", cr.name)
	capture("change_request_created")
	return cr


@frappe.whitelist()
def check_route_available(
	wiki_space: str,
	route: str,
	cr_name: str | None = None,
	exclude_doc_key: str | None = None,
) -> dict[str, Any]:
	"""Report whether `route` is free, across live documents and an optional CR.

	Live-only validation (`validate_unique_route_for_leaves`) fires at merge time,
	long after the author has moved on. The create dialog calls this while the
	author types so the clash is visible at the moment it is caused. `cr_name` is
	optional because the draft CR is created lazily — the dialog can open before
	one exists.
	"""
	if not frappe.has_permission("Wiki Space", "read", wiki_space):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	sanitized = sanitize_route(route)
	if not sanitized:
		return {"route": "", "available": False}

	live_filters = {"route": sanitized, "is_group": 0}
	if exclude_doc_key:
		live_filters["doc_key"] = ("!=", exclude_doc_key)
	if frappe.db.get_value("Wiki Document", live_filters, "name"):
		return {"route": sanitized, "available": False}

	if cr_name:
		cr = frappe.get_doc("Wiki Change Request", cr_name)
		cr.check_permission("read")
		for doc_key, item in get_revision_item_map(cr.head_revision).items():
			if doc_key == exclude_doc_key or item.get("is_deleted") or item.get("is_group"):
				continue
			if (item.get("route") or "") == sanitized:
				return {"route": sanitized, "available": False}

	return {"route": sanitized, "available": True}


@frappe.whitelist()
def create_cr_page(
	name: str,
	parent_key: str,
	title: str,
	slug: str | None = None,
	is_group: int = 0,
	is_published: int = 1,
	content: str | None = None,
	order_index: int | None = None,
	is_external_link: int = 0,
	external_url: str | None = None,
	is_tab: int = 0,
	tab_icon: str | None = None,
	route: str | None = None,
) -> str:
	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)
	new_key = _create_cr_item(
		cr,
		parent_key=parent_key,
		title=title,
		slug=slug,
		route=route,
		is_group=bool(is_group),
		is_published=bool(is_published),
		content=content or "",
		is_external_link=bool(is_external_link),
		external_url=external_url,
		order_index=order_index,
		is_tab=bool(is_tab),
		tab_icon=tab_icon,
	)
	mark_hashes_stale(cr.head_revision)
	touch_change_request(cr.name)
	_bump_operation_version(cr)
	_bump_structure_version(cr)
	return new_key


@frappe.whitelist()
def update_cr_page(name: str, doc_key: str, fields: dict[str, Any]) -> None:
	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)
	_update_cr_item(cr, doc_key, fields)
	mark_hashes_stale(cr.head_revision)
	touch_change_request(cr.name)
	_bump_operation_version(cr)


@frappe.whitelist()
def move_cr_page(name: str, doc_key: str, new_parent_key: str, new_order_index: int | None = None) -> None:
	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)
	_move_cr_item(cr, doc_key, new_parent_key, order_index=new_order_index)
	mark_hashes_stale(cr.head_revision)
	touch_change_request(cr.name)
	_bump_operation_version(cr)
	_bump_structure_version(cr)


@frappe.whitelist()
def reorder_cr_children(name: str, parent_key: str, ordered_doc_keys: list[str]) -> None:
	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)
	_reorder_cr_children(cr, parent_key, ordered_doc_keys)
	mark_hashes_stale(cr.head_revision)
	touch_change_request(cr.name)
	_bump_operation_version(cr)
	_bump_structure_version(cr)


@frappe.whitelist()
def delete_cr_page(name: str, doc_key: str) -> None:
	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)
	_set_cr_item_deleted(cr, doc_key, True)
	mark_hashes_stale(cr.head_revision)
	touch_change_request(cr.name)
	_bump_operation_version(cr)
	_bump_structure_version(cr)


@frappe.whitelist()
def restore_cr_page(name: str, doc_key: str) -> None:
	"""Undo a deletion still staged in this change request."""
	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)
	_set_cr_item_deleted(cr, doc_key, False)
	mark_hashes_stale(cr.head_revision)
	touch_change_request(cr.name)
	_bump_operation_version(cr)
	_bump_structure_version(cr)


# --- Batch operation endpoint -------------------------------------------------------


def _is_retried_create(cr: Document, doc_key: Any) -> bool:
	"""Check a key the client chose, and whether this change request already created it."""
	if not isinstance(doc_key, str) or not CLIENT_DOC_KEY_PATTERN.match(doc_key):
		frappe.throw(_("doc_key must be 12 to 32 letters and digits"))
	# A merge finds a page by doc_key across all spaces, so reusing a key would overwrite that page.
	if frappe.db.exists("Wiki Document", {"doc_key": doc_key}) or get_revision_item(
		cr.base_revision, doc_key
	):
		frappe.throw(_("This doc_key is already in use"))
	return bool(frappe.db.exists("Wiki Revision Item", {"revision": cr.head_revision, "doc_key": doc_key}))


def _resolve_temp_key(key: str | None, temp_key_map: dict[str, str]) -> str | None:
	if key is None:
		return None
	return temp_key_map.get(key, key)


def _apply_operation(
	*,
	cr: Document,
	op: dict[str, Any],
	temp_key_map: dict[str, str],
	affected_doc_keys: set[str],
	deleted_doc_keys: set[str],
	content_doc_keys: set[str],
) -> None:
	op_type = op.get("type")

	if op_type == "create_node":
		temp_key = op.get("temp_key")
		doc_key = op.get("doc_key")
		if not (temp_key or doc_key):
			frappe.throw(_("create_node operation requires doc_key or temp_key"))
		title = op.get("title")
		if title is None:
			frappe.throw(_("create_node operation requires title"))
		if doc_key and _is_retried_create(cr, doc_key):
			affected_doc_keys.add(doc_key)
			content_doc_keys.add(doc_key)
			return
		new_key = _create_cr_item(
			cr,
			doc_key=doc_key,
			parent_key=_resolve_temp_key(op.get("parent_key"), temp_key_map),
			title=title,
			slug=op.get("slug"),
			is_group=bool(op.get("is_group")),
			is_published=bool(op.get("is_published", True)),
			content=op.get("content") or "",
			is_external_link=bool(op.get("is_external_link")),
			external_url=op.get("external_url"),
			order_index=op.get("order_index"),
			route=op.get("route"),
			is_tab=bool(op.get("is_tab")),
			tab_icon=op.get("tab_icon"),
		)
		if temp_key:
			temp_key_map[temp_key] = new_key
		affected_doc_keys.add(new_key)
		if op.get("content") is not None:
			content_doc_keys.add(new_key)
		return

	if op_type == "update_node":
		doc_key = _resolve_temp_key(op.get("doc_key"), temp_key_map)
		if not doc_key:
			frappe.throw(_("update_node operation requires doc_key"))
		fields = op.get("fields") or {}
		_update_cr_item(cr, doc_key, fields)
		affected_doc_keys.add(doc_key)
		return

	if op_type == "update_content":
		doc_key = _resolve_temp_key(op.get("doc_key"), temp_key_map)
		if not doc_key:
			frappe.throw(_("update_content operation requires doc_key"))
		if "content" not in op:
			frappe.throw(_("update_content operation requires content"))
		fields: dict[str, Any] = {"content": op.get("content")}
		if op.get("title") is not None:
			fields["title"] = op["title"]
		_update_cr_item(cr, doc_key, fields)
		affected_doc_keys.add(doc_key)
		content_doc_keys.add(doc_key)
		return

	if op_type == "delete_node":
		doc_key = _resolve_temp_key(op.get("doc_key"), temp_key_map)
		if not doc_key:
			frappe.throw(_("delete_node operation requires doc_key"))
		deleted = _set_cr_item_deleted(cr, doc_key, True)
		deleted_doc_keys.update(deleted)
		return

	if op_type == "restore_node":
		doc_key = _resolve_temp_key(op.get("doc_key"), temp_key_map)
		if not doc_key:
			frappe.throw(_("restore_node operation requires doc_key"))
		affected_doc_keys.update(_set_cr_item_deleted(cr, doc_key, False))
		return

	if op_type == "move_node":
		doc_key = _resolve_temp_key(op.get("doc_key"), temp_key_map)
		if not doc_key:
			frappe.throw(_("move_node operation requires doc_key"))
		target_parent = _resolve_temp_key(op.get("target_parent_key"), temp_key_map)
		_move_cr_item(cr, doc_key, target_parent, order_index=op.get("order_index"))
		affected_doc_keys.add(doc_key)
		return

	if op_type == "reorder_children":
		parent_key = _resolve_temp_key(op.get("parent_key"), temp_key_map)
		ordered = [_resolve_temp_key(k, temp_key_map) for k in (op.get("ordered_doc_keys") or [])]
		ordered = [k for k in ordered if k is not None]
		affected = _reorder_cr_children(cr, parent_key, ordered)
		affected_doc_keys.update(affected)
		return

	frappe.throw(_("Unknown operation type: {0}").format(op_type))


@frappe.whitelist()
def apply_cr_operations(
	name: str,
	base_version: int | str | None = None,
	operations: list[dict[str, Any]] | str | None = None,
	base_structure_version: int | str | None = None,
) -> dict[str, Any]:
	"""Apply an ordered batch of operations to a Change Request head revision.

	The whole batch lives inside Frappe's request transaction, so any failure rolls
	back every preceding operation. Temp keys created in earlier operations are
	resolved for later operations in the same batch via `temp_key_map`.

	`base_version` guards the whole draft. `base_structure_version` guards the tree,
	and `base_content_hash` on an `update_content` op guards that page.
	"""
	if isinstance(operations, str):
		operations = frappe.parse_json(operations)
	if not isinstance(operations, list) or not operations:
		frappe.throw(_("operations must be a non-empty list"))

	cr = _lock_and_load_cr(name)
	cr.check_permission("write")
	_assert_editable(cr)

	from wiki.permissions import assert_space_writable

	assert_space_writable(cr.wiki_space)

	current_version = int(cr.operation_version or 0)
	if base_version is not None:
		try:
			client_version = int(base_version)
		except (TypeError, ValueError):
			frappe.throw(_("base_version must be an integer"))
		# Only flag a conflict when the client is behind. If the client is somehow
		# ahead (e.g. it cached a future value), we still apply — the server is
		# the source of truth and will hand back the new version.
		if client_version < current_version:
			return {
				"ok": False,
				"error": "version_conflict",
				"current_version": current_version,
				"message": _("This draft has changed elsewhere. Reload latest."),
			}

	_assert_snapshot_is_current(cr)
	applied_op_ids = frappe.parse_json(cr.applied_op_ids) or []
	replayed_ops, operations = _split_replayed_ops(operations, applied_op_ids)
	conflict = _find_conflict(cr, operations, base_structure_version)
	if conflict:
		return conflict

	temp_key_map: dict[str, str] = {}
	affected_doc_keys: set[str] = {op["doc_key"] for op in replayed_ops if op.get("doc_key")}
	deleted_doc_keys: set[str] = set()
	content_doc_keys: set[str] = set(affected_doc_keys)
	by_type: dict[str, int] = {}

	for op in operations:
		if not isinstance(op, dict):
			frappe.throw(_("Each operation must be an object"))
		op_type = op.get("type")
		if not op_type:
			frappe.throw(_("Operation is missing 'type'"))
		by_type[op_type] = by_type.get(op_type, 0) + 1
		_apply_operation(
			cr=cr,
			op=op,
			temp_key_map=temp_key_map,
			affected_doc_keys=affected_doc_keys,
			deleted_doc_keys=deleted_doc_keys,
			content_doc_keys=content_doc_keys,
		)

	# An item that was created or touched and then deleted in the same batch
	# belongs only in deleted_doc_keys, not in items[].
	affected_doc_keys -= deleted_doc_keys

	# A batch that is all replays wrote nothing, so nothing moves.
	if operations:
		mark_hashes_stale(cr.head_revision)
		touch_change_request(cr.name)
		_record_applied_op_ids(cr, operations, applied_op_ids)
		new_version = _bump_operation_version(cr)
	else:
		new_version = int(cr.operation_version or 0)

	items: list[dict[str, Any]] = []
	for dk in affected_doc_keys:
		payload = _serialize_cr_item(cr, dk, include_content=(dk in content_doc_keys))
		if payload:
			items.append(payload)

	result = {
		"ok": True,
		"current_version": new_version,
		"temp_key_map": temp_key_map,
		"items": items,
		"deleted_doc_keys": list(deleted_doc_keys),
		"change_summary": {"count": len(operations), "by_type": by_type},
		"changes": _diff_revision_items(
			get_revision_item_map(cr.base_revision),
			get_revision_item_map(cr.head_revision),
		),
	}
	# Only a batch that changed the tree reports it: a client adopts its own bump and nothing else.
	if any(op["type"] in STRUCTURE_OPERATIONS for op in operations):
		result["structure_version"] = _bump_structure_version(cr)
	return result


def _split_replayed_ops(
	operations: list[Any], applied_op_ids: list[str]
) -> tuple[list[dict[str, Any]], list[Any]]:
	replayed, remaining = [], []
	for op in operations:
		op_id = op.get("op_id") if isinstance(op, dict) else None
		if op_id is not None and (not isinstance(op_id, str) or len(op_id) > MAX_OP_ID_LENGTH):
			frappe.throw(_("op_id must be a string of at most {0} characters").format(MAX_OP_ID_LENGTH))
		(replayed if op_id in applied_op_ids else remaining).append(op)
	return replayed, remaining


def _record_applied_op_ids(cr: Document, operations: list[dict[str, Any]], applied_op_ids: list[str]) -> None:
	new_ids = [op["op_id"] for op in operations if op.get("op_id")]
	if not new_ids:
		return
	# A retry older than this many ops applies again. A table would remove the ceiling.
	cr.applied_op_ids = frappe.as_json((applied_op_ids + new_ids)[-MAX_APPLIED_OP_IDS:], indent=None)
	frappe.db.set_value(
		"Wiki Change Request", cr.name, "applied_op_ids", cr.applied_op_ids, update_modified=False
	)


def _assert_snapshot_is_current(cr: Document) -> None:
	"""After a lock wait, plain reads still use the old snapshot, so refuse rather than build on it."""
	if cint(frappe.db.get_value("Wiki Change Request", cr.name, "operation_version")) != cr.operation_version:
		frappe.throw(_("This draft just changed. Please try again."), frappe.TimestampMismatchError)


def _find_conflict(
	cr: Document, operations: list[dict[str, Any]], base_structure_version: int | str | None
) -> dict[str, Any] | None:
	"""Runs before any write, because a returned error still commits the request."""
	if (
		operations
		and base_structure_version is not None
		and cint(base_structure_version) < int(cr.structure_version or 0)
	):
		return {
			"ok": False,
			"error": "structure_conflict",
			"structure_version": int(cr.structure_version or 0),
			"message": _("This draft has changed elsewhere. Reload latest."),
		}
	for op in operations:
		if isinstance(op, dict) and op.get("type") == "update_content" and _page_changed_since(cr, op):
			return {
				"ok": False,
				"error": "page_conflict",
				"doc_key": op.get("doc_key"),
				"message": _("This draft has changed elsewhere. Reload latest."),
			}
	return None


def _page_changed_since(cr: Document, op: dict[str, Any]) -> bool:
	base_hash = op.get("base_content_hash")
	if not base_hash:
		return False
	# A page created in this batch has only a temp key here, and nothing to conflict with.
	item = get_revision_item(cr.head_revision, op.get("doc_key"))
	if not item:
		return False
	_content, current_hash = get_blob_content_and_hash(item.get("content_blob"))
	return current_hash not in (base_hash, content_hash(op.get("content") or ""))


def _node_location(item_map: dict[str, dict[str, Any]], doc_key: str) -> dict[str, Any] | None:
	"""Ancestor-title path and 1-based sibling position for a node.

	Used to render a reorder as "where it sat" → "where it sits now" rather than
	a meaningless content diff. Returns `None` if the node isn't in this map.
	"""
	item = item_map.get(doc_key)
	if not item:
		return None

	# Walk parent links up to the root, collecting ancestor titles. The space's
	# root group (the top-level node with no parent of its own) is structural, not
	# a real breadcrumb segment, so it is left out.
	titles: list[str] = []
	seen: set[str] = set()
	cursor = item
	while cursor.get("parent_key") and cursor["parent_key"] not in seen:
		seen.add(cursor.get("doc_key"))
		parent = item_map.get(cursor["parent_key"])
		if not parent or not parent.get("parent_key"):
			break
		titles.append(parent.get("title") or _("Untitled"))
		cursor = parent
	titles.reverse()

	# Rank among non-deleted siblings sharing the same parent, ordered as shown.
	siblings = [
		it
		for it in item_map.values()
		if it.get("parent_key") == item.get("parent_key") and not it.get("is_deleted")
	]
	siblings.sort(key=lambda it: it.get("order_index") if it.get("order_index") is not None else 0)
	position = next(
		(idx + 1 for idx, it in enumerate(siblings) if it.get("doc_key") == doc_key),
		None,
	)

	return {"path": titles, "position": position, "total": len(siblings)}


def _sibling_position_map(item_map: dict[str, dict[str, Any]]) -> dict[str, int]:
	"""1-based position of each non-deleted node among its siblings.

	Lets reorder detection compare *actual position* rather than the raw
	`order_index` integer, which gets renumbered for every sibling whenever any
	one of them moves — flagging untouched pages as "reordered" by accident.
	"""
	by_parent: dict[str | None, list[tuple[str, int]]] = {}
	for key, item in item_map.items():
		if item.get("is_deleted"):
			continue
		order = item.get("order_index") if item.get("order_index") is not None else 0
		by_parent.setdefault(item.get("parent_key"), []).append((key, order))

	positions: dict[str, int] = {}
	for siblings in by_parent.values():
		siblings.sort(key=lambda pair: pair[1])
		for index, (key, _order) in enumerate(siblings):
			positions[key] = index + 1
	return positions


@frappe.whitelist()
def diff_change_request(name: str, scope: str = "summary", doc_key: str | None = None):
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("read")
	base_items, head_items = _diff_sides(cr)
	return _diff_revision_items(base_items, head_items, scope, doc_key)


@frappe.whitelist(methods=["GET"])
def get_change_request_review(name: str) -> dict[str, Any]:
	"""The author, the last reviewer, the assignees, and every changed page with both sides as markdown and reader HTML."""
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("read")
	pages = rendered_changes(*_diff_sides(cr), cr.wiki_space)
	assigned = _assigned_users(cr.get("_assign"))
	users = user_cards({user for user in (cr.owner, cr.reviewed_by, *assigned) if user})
	return {
		"author": users[cr.owner],
		"reviewer": users.get(cr.reviewed_by),
		"assignees": [{"name": user, **users[user]} for user in assigned],
		"pages": pages,
	}


def _diff_sides(cr: Document) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
	"""The two sides of a change request's diff. Once merged, main before the merge and what its pages became."""
	base_items = get_revision_item_map(cr.base_revision)
	head_items = get_revision_item_map(cr.head_revision)
	main_before = _main_before_merge(cr)
	if not main_before:
		return base_items, head_items

	before = get_revision_item_map(main_before)
	merged = get_revision_item_map(cr.merge_revision)
	after = dict(before)
	for key in changed_doc_keys(base_items, head_items):
		if key in merged:
			after[key] = merged[key]
		else:
			after.pop(key, None)
	return before, after


def _main_before_merge(cr: Document) -> str | None:
	merged_at = cr.merge_revision and frappe.db.get_value("Wiki Revision", cr.merge_revision, "created_at")
	if not merged_at:
		return None
	# Older merges stored the change request's base as their parent, so only the time order is reliable.
	previous = frappe.get_all(
		"Wiki Revision",
		filters={
			"wiki_space": cr.wiki_space,
			"is_working": 0,
			"created_at": ("<=", merged_at),
			"name": ("!=", cr.merge_revision),
		},
		pluck="name",
		order_by="created_at desc, creation desc",
		limit=1,
	)
	return previous[0] if previous else None


def rendered_changes(
	base_items: dict[str, dict[str, Any]],
	head_items: dict[str, dict[str, Any]],
	wiki_space: str,
	doc_key: str | None = None,
) -> list[dict[str, Any]]:
	"""Each changed page with both sides rendered, or only `doc_key` when given."""
	changes = _diff_revision_items(base_items, head_items)
	if doc_key:
		changes = [change for change in changes if change["doc_key"] == doc_key]

	keys = [change["doc_key"] for change in changes]
	base_contents = get_contents_for_items({key: base_items[key] for key in keys if key in base_items})
	head_contents = get_contents_for_items({key: head_items[key] for key in keys if key in head_items})

	pages = []
	for change in changes:
		key = change["doc_key"]
		page = {
			**change,
			"base": _rendered_side(base_items.get(key), base_contents.get(key), wiki_space),
			"head": _rendered_side(head_items.get(key), head_contents.get(key), wiki_space),
			"location": {
				"base": _node_location(base_items, key),
				"head": _node_location(head_items, key),
			},
		}
		pages.append(page)
	return pages


def _rendered_side(
	item: dict[str, Any] | None, content: str | None, wiki_space: str
) -> dict[str, Any] | None:
	if not item or item.get("is_deleted"):
		return None
	content = content or ""
	return {
		"title": item.get("title"),
		"content": content,
		"html": resolve_wiki_links(render_markdown(content), wiki_space),
	}


def _diff_revision_items(
	base_items: dict[str, dict[str, Any]],
	head_items: dict[str, dict[str, Any]],
	scope: str = "summary",
	doc_key: str | None = None,
):
	base_contents: dict[str, str] = {}
	head_contents: dict[str, str] = {}

	def normalize(item: dict[str, Any] | None, content: str | None = None) -> dict[str, Any] | None:
		if not item or item.get("is_deleted"):
			return None
		result = {
			"title": item.get("title"),
			"slug": item.get("slug"),
			"route": item.get("route"),
			"is_group": item.get("is_group"),
			"is_tab": item.get("is_tab"),
			"tab_icon": item.get("tab_icon"),
			"is_published": item.get("is_published"),
			"is_external_link": item.get("is_external_link"),
			"external_url": item.get("external_url"),
			"parent_key": item.get("parent_key"),
			"order_index": item.get("order_index"),
			"content_hash": item.get("content_hash"),
		}
		if content is not None:
			result["content"] = content
		return result

	if scope == "page" and doc_key:
		if doc_key in base_items:
			base_contents = get_contents_for_items({doc_key: base_items.get(doc_key)})
		if doc_key in head_items:
			head_contents = get_contents_for_items({doc_key: head_items.get(doc_key)})
		base = normalize(base_items.get(doc_key), base_contents.get(doc_key, ""))
		head = normalize(head_items.get(doc_key), head_contents.get(doc_key, ""))
		# Location (ancestor path + sibling position) so a pure reorder can be
		# shown as a structural before/after instead of an empty content diff.
		location = {
			"base": _node_location(base_items, doc_key),
			"head": _node_location(head_items, doc_key),
		}
		return {"doc_key": doc_key, "base": base, "head": head, "location": location}

	changes = []
	base_positions = _sibling_position_map(base_items)
	head_positions = _sibling_position_map(head_items)
	all_keys = set(base_items) | set(head_items)
	for key in all_keys:
		base = normalize(base_items.get(key))
		head = normalize(head_items.get(key))
		head_item = head_items.get(key) or {}
		base_item = base_items.get(key) or {}
		# Use modified timestamp from head revision item for ordering
		modified = head_item.get("modified") or base_item.get("modified")
		if base is None and head is None:
			continue
		if base is None and head is not None:
			changes.append(
				{
					"doc_key": key,
					"change_type": "added",
					"title": head.get("title"),
					"is_group": head.get("is_group"),
					"is_tab": head.get("is_tab"),
					"is_external_link": head.get("is_external_link"),
					"external_url": head.get("external_url"),
					"_modified": modified,
				}
			)
			continue
		if base is not None and head is None:
			changes.append(
				{
					"doc_key": key,
					"change_type": "deleted",
					"title": base.get("title"),
					"is_group": base.get("is_group"),
					"is_tab": base.get("is_tab"),
					"is_external_link": base.get("is_external_link"),
					"external_url": base.get("external_url"),
					"_modified": modified,
				}
			)
			continue
		if base != head:
			change_type = "modified"
			metadata_fields = [
				"title",
				"slug",
				"route",
				"is_group",
				"is_published",
				"parent_key",
				"is_external_link",
				"external_url",
				"is_tab",
				"tab_icon",
			]
			metadata_changed = any(base.get(field) != head.get(field) for field in metadata_fields)
			content_changed = base.get("content_hash") != head.get("content_hash")
			if base.get("content_hash") is None and head.get("content_hash") is None:
				base_blob = (base_items.get(key) or {}).get("content_blob")
				head_blob = (head_items.get(key) or {}).get("content_blob")
				content_changed = base_blob != head_blob
			# Compare actual sibling position, not the raw order_index: a reorder
			# renumbers every sibling, so order_index alone falsely flags pages
			# that never moved.
			position_changed = base_positions.get(key) != head_positions.get(key)
			if not metadata_changed and not content_changed:
				# Order-index churn with no real position change is noise — skip it.
				if not position_changed:
					continue
				change_type = "reordered"
			changes.append(
				{
					"doc_key": key,
					"change_type": change_type,
					"title": head.get("title") or base.get("title"),
					"is_group": head.get("is_group")
					if head.get("is_group") is not None
					else base.get("is_group"),
					"is_tab": head.get("is_tab") if head.get("is_tab") is not None else base.get("is_tab"),
					"is_external_link": head.get("is_external_link")
					if head.get("is_external_link") is not None
					else base.get("is_external_link"),
					"external_url": head.get("external_url") or base.get("external_url"),
					"_modified": modified,
				}
			)

	# Sort by modification time (oldest first = order in which changes were made)
	changes.sort(key=lambda c: c.get("_modified") or "")
	# Remove internal _modified field before returning
	for change in changes:
		change.pop("_modified", None)

	return changes


@frappe.whitelist()
def submit_change_request(name: str) -> None:
	"""Send a Draft / Changes-Requested CR into review.

	The author submits their own work; no reviewer is picked here (reviewer
	discovery is native assignment, see the review-flow spec). We re-check
	server-side that the CR actually has changes — the UI gate is not enough.
	"""
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("write")
	_assert_status(cr, {"Draft", "Changes Requested"})

	if not has_revision_changes(cr.base_revision, cr.head_revision):
		frappe.throw(_("There are no changes to submit for review."), frappe.ValidationError)

	cr.status = "In Review"
	cr.save()


@frappe.whitelist()
def approve_change_request(name: str) -> None:
	"""Approve an in-review CR. Does not publish — merge is a separate action."""
	cr = frappe.get_doc("Wiki Change Request", name)
	if not _can_merge(cr.wiki_space):
		frappe.throw(
			_("You do not have permission to review change requests in this space."),
			frappe.PermissionError,
		)
	_assert_status(cr, {"In Review"})

	cr.status = "Approved"
	cr.reviewed_by = frappe.session.user
	cr.reviewed_at = now_datetime()
	cr.save()
	cr.add_comment("Comment", _("Approved this change request."))
	_notify_cr_owner(cr, _("Your change request “{0}” was approved.").format(cr.title))


@frappe.whitelist()
def request_changes(name: str, comment: str) -> None:
	"""Send an in-review (or approved) CR back to the author with feedback.

	The comment is required — it is the author's only signal for what to fix —
	and is stored on the CR so the author's banner can surface it.
	"""
	comment = (comment or "").strip()
	if not comment:
		frappe.throw(_("Please provide feedback explaining what needs to change."), frappe.ValidationError)

	cr = frappe.get_doc("Wiki Change Request", name)
	if not _can_merge(cr.wiki_space):
		frappe.throw(
			_("You do not have permission to review change requests in this space."),
			frappe.PermissionError,
		)
	_assert_status(cr, {"In Review", "Approved"})

	cr.status = "Changes Requested"
	frappe.db.delete("Wiki Merge Conflict", {"change_request": cr.name})
	cr.review_comment = comment
	cr.reviewed_by = frappe.session.user
	cr.reviewed_at = now_datetime()
	cr.save()
	cr.add_comment("Comment", _("Requested changes: {0}").format(comment))
	_notify_cr_owner(cr, _("Changes were requested on your change request “{0}”.").format(cr.title))


@frappe.whitelist()
def reject_change_request(name: str, comment: str) -> None:
	"""Reject a CR under review, including one waiting on the author for changes.
	Terminal: it will not be merged.

	Like `request_changes` a comment is required (it is the rejection reason the
	author reads), but unlike it `Rejected` is a dead end: the author cannot
	resubmit, only archive-and-start-over.
	"""
	comment = (comment or "").strip()
	if not comment:
		frappe.throw(_("Please provide a reason for rejecting this change request."), frappe.ValidationError)

	cr = frappe.get_doc("Wiki Change Request", name)
	if not _can_merge(cr.wiki_space):
		frappe.throw(
			_("You do not have permission to review change requests in this space."),
			frappe.PermissionError,
		)
	_assert_status(cr, {"In Review", "Approved", "Changes Requested"})

	cr.status = "Rejected"
	cr.review_comment = comment
	cr.reviewed_by = frappe.session.user
	cr.reviewed_at = now_datetime()
	cr.rejected_at = now_datetime()
	cr.save()
	cr.add_comment("Comment", _("Rejected this change request: {0}").format(comment))
	_notify_cr_owner(cr, _("Your change request “{0}” was rejected.").format(cr.title))


@frappe.whitelist()
def withdraw_change_request(name: str) -> None:
	"""Author pulls an in-review CR back to Draft, re-opening it for editing.

	Author (owner) only; managers may also withdraw. No comment — this is the
	author retracting their own submission, not a reviewer decision.
	"""
	from wiki.permissions import _is_manager

	cr = frappe.get_doc("Wiki Change Request", name)
	if cr.owner != frappe.session.user and not _is_manager():
		frappe.throw(
			_("Only the author can withdraw this change request."),
			frappe.PermissionError,
		)
	_assert_status(cr, {"In Review"})

	cr.status = "Draft"
	cr.save()


@frappe.whitelist()
def merge_change_request(name: str) -> str:
	cr = _lock_and_load_cr(name)
	if not _can_merge(cr.wiki_space):
		frappe.throw(
			_("You do not have permission to merge change requests in this space."),
			frappe.PermissionError,
		)

	# Merge requires an explicit Approved decision; reject anything already
	# finalized so a re-fired request can't re-merge or revive a closed CR.
	_assert_status(cr, {"Approved"})

	flush_pending_revision_syncs()

	space = lock_wiki_space(cr.wiki_space)

	if cr.base_revision == space.main_revision:
		return _fast_forward_merge(cr, space)
	return _three_way_merge(cr, space)


@frappe.whitelist()
def get_merge_conflicts(name: str) -> list[dict[str, Any]]:
	"""Return open merge conflicts for a change request."""
	cr_space = frappe.db.get_value("Wiki Change Request", name, "wiki_space")
	if not _can_merge(cr_space):
		frappe.throw(
			_("You do not have permission to view merge conflicts in this space."),
			frappe.PermissionError,
		)

	conflicts = frappe.get_all(
		"Wiki Merge Conflict",
		filters={"change_request": name, "status": "Open"},
		fields=["name", "doc_key", "conflict_type", "ours_payload", "theirs_payload"],
	)

	for conflict in conflicts:
		ours = conflict.get("ours_payload")
		theirs = conflict.get("theirs_payload")
		if isinstance(ours, str):
			ours = frappe.parse_json(ours)
		if isinstance(theirs, str):
			theirs = frappe.parse_json(theirs)
		conflict["ours_title"] = (ours or {}).get("title", "")
		conflict["theirs_title"] = (theirs or {}).get("title", "")

		# Resolve content from content_blob references
		ours_blob = (ours or {}).get("content_blob")
		theirs_blob = (theirs or {}).get("content_blob")
		conflict["ours_content"] = (
			(frappe.get_value("Wiki Content Blob", ours_blob, "content") or "") if ours_blob else ""
		)
		conflict["theirs_content"] = (
			(frappe.get_value("Wiki Content Blob", theirs_blob, "content") or "") if theirs_blob else ""
		)

	return conflicts


@frappe.whitelist()
def resolve_merge_conflict(conflict_name: str, resolution: str) -> None:
	"""Resolve a single merge conflict by choosing 'ours' or 'theirs'."""
	if resolution not in ("ours", "theirs"):
		frappe.throw(_("Resolution must be 'ours' or 'theirs'."), frappe.ValidationError)

	conflict = frappe.get_doc("Wiki Merge Conflict", conflict_name)

	# Validate the parent change request is in an allowed state
	cr = frappe.get_doc("Wiki Change Request", conflict.change_request)

	if not _can_merge(cr.wiki_space):
		frappe.throw(
			_("You do not have permission to resolve conflicts in this space."),
			frappe.PermissionError,
		)
	if cr.status in ("Merged", "Archived"):
		frappe.throw(_("Cannot resolve conflicts for a finalized Change Request."), frappe.ValidationError)

	if conflict.status == "Resolved":
		frappe.throw(_("Conflict is already resolved."), frappe.ValidationError)

	payload = conflict.ours_payload if resolution == "ours" else conflict.theirs_payload
	if isinstance(payload, str):
		payload = frappe.parse_json(payload)

	conflict.resolution = resolution
	conflict.resolved_payload = payload
	conflict.resolved_by = frappe.session.user
	conflict.resolved_at = now_datetime()
	conflict.status = "Resolved"
	conflict.save(ignore_permissions=True)


@frappe.whitelist()
def retry_merge_after_resolution(name: str) -> str:
	"""Retry a merge after all conflicts have been resolved."""
	cr = _lock_and_load_cr(name)
	if not _can_merge(cr.wiki_space):
		frappe.throw(
			_("You do not have permission to merge in this space."),
			frappe.PermissionError,
		)
	_assert_status(cr, {"Approved"})

	flush_pending_revision_syncs()

	space = lock_wiki_space(cr.wiki_space)

	# Verify all conflicts are resolved
	open_conflicts = frappe.db.count("Wiki Merge Conflict", {"change_request": name, "status": "Open"})
	if open_conflicts:
		frappe.throw(
			_("{0} conflict(s) still unresolved.").format(open_conflicts),
			frappe.ValidationError,
		)

	resolved_conflicts = frappe.get_all(
		"Wiki Merge Conflict",
		filters={"change_request": name, "status": "Resolved"},
		fields=["doc_key", "resolved_payload", "resolution"],
	)
	resolved_map: dict[str, dict[str, Any]] = {}
	resolution_side: dict[str, str] = {}
	for rc in resolved_conflicts:
		payload = rc.get("resolved_payload")
		if isinstance(payload, str):
			payload = frappe.parse_json(payload)
		resolved_map[rc["doc_key"]] = payload
		resolution_side[rc["doc_key"]] = rc.get("resolution", "")

	# Rebuild the merge: start from current main, apply non-conflicting + resolved
	base_items = get_revision_item_map(cr.base_revision)
	ours_items = get_revision_item_map(space.main_revision)
	theirs_items = get_revision_item_map(cr.head_revision)

	main_changed = changed_doc_keys(base_items, ours_items)
	head_changed = changed_doc_keys(base_items, theirs_items)
	changed_keys = main_changed | head_changed

	base_subset = {k: base_items[k] for k in changed_keys if k in base_items}
	ours_subset = {k: ours_items[k] for k in changed_keys if k in ours_items}
	theirs_subset = {k: theirs_items[k] for k in changed_keys if k in theirs_items}

	base_contents = get_contents_for_items(base_subset)
	ours_contents = get_contents_for_items(ours_subset)
	theirs_contents = get_contents_for_items(theirs_subset)

	# Start with current main state
	merged_items: dict[str, dict[str, Any]] = {}
	for key, item in ours_items.items():
		normalized = normalize_item(item)
		if normalized:
			merged_items[key] = normalized

	new_conflicts = []
	for key in changed_keys:
		if key in resolved_map:
			# Use the resolved payload (with content_blob already set)
			resolved = resolved_map[key]
			if resolved:
				# Ensure content_blob exists — resolve from the chosen side's payload
				if not resolved.get("content_blob"):
					# Re-derive content blob from ours/theirs content
					res = resolution_side.get(key)
					if res:
						content = (
							ours_contents.get(key, "") if res == "ours" else theirs_contents.get(key, "")
						)
						resolved = with_content_blob(resolved, content)
				merged_items[key] = resolved
			else:
				merged_items.pop(key, None)
			continue

		base = normalize_item(base_items.get(key))
		ours = normalize_item(ours_items.get(key))
		theirs = normalize_item(theirs_items.get(key))
		base_content = base_contents.get(key, "")
		ours_content = ours_contents.get(key, "")
		theirs_content = theirs_contents.get(key, "")

		result, _conflict_type = merge_items(base, ours, theirs, base_content, ours_content, theirs_content)
		if _conflict_type:
			new_conflicts.append(
				{
					"doc_key": key,
					"type": _conflict_type,
					"base": base,
					"ours": ours,
					"theirs": theirs,
				}
			)
			continue
		if result:
			merged_items[key] = result
		else:
			merged_items.pop(key, None)

	if new_conflicts:
		for conflict_data in new_conflicts:
			conflict_doc = frappe.new_doc("Wiki Merge Conflict")
			conflict_doc.change_request = cr.name
			conflict_doc.doc_key = conflict_data["doc_key"]
			conflict_doc.conflict_type = conflict_data["type"]
			conflict_doc.base_payload = conflict_data["base"]
			conflict_doc.ours_payload = conflict_data["ours"]
			conflict_doc.theirs_payload = conflict_data["theirs"]
			conflict_doc.status = "Open"
			conflict_doc.insert(ignore_permissions=True)

		if not frappe.flags.in_test:
			frappe.db.commit()  # nosemgrep: frappe-manual-commit

		frappe.throw(
			_("{0} new conflict(s) detected during merge retry.").format(len(new_conflicts)),
			frappe.ValidationError,
		)

	_fix_orphaned_items(merged_items, ours_items)
	merge_revision = create_merge_revision(cr, merged_items, space.main_revision)

	frappe.flags.in_apply_merge_revision = True
	try:
		_apply_merge_changes_only(space, merge_revision, ours_items)
	finally:
		frappe.flags.in_apply_merge_revision = False

	_finalize_merge(cr, merge_revision)
	return merge_revision.name


@frappe.whitelist()
def check_outdated(name: str) -> int:
	cr = frappe.get_doc("Wiki Change Request", name)
	cr.check_permission("write")

	flush_pending_revision_syncs()

	main_revision = frappe.get_value("Wiki Space", cr.wiki_space, "main_revision")
	outdated = 1 if main_revision and main_revision != cr.base_revision else 0
	frappe.db.set_value("Wiki Change Request", cr.name, "outdated", outdated)
	return outdated


def _fast_forward_merge(cr: Document, space: Document) -> str:
	"""Fast-forward merge: no concurrent changes since CR was created."""
	base_items = get_revision_item_map(cr.base_revision)
	effective_items = get_revision_item_map(cr.head_revision)

	merged_items: dict[str, dict[str, Any]] = {}
	for key, item in effective_items.items():
		normalized = normalize_item(item)
		if normalized:
			merged_items[key] = normalized

	_fix_orphaned_items(merged_items, effective_items)
	merge_revision = create_merge_revision(cr, merged_items, space.main_revision)

	frappe.flags.in_apply_merge_revision = True
	try:
		_apply_merge_changes_only(space, merge_revision, base_items)
	finally:
		frappe.flags.in_apply_merge_revision = False

	_finalize_merge(cr, merge_revision)
	return merge_revision.name


def _three_way_merge(cr: Document, space: Document) -> str:
	"""Three-way merge: concurrent changes require conflict resolution."""
	base_items = get_revision_item_map(cr.base_revision)
	ours_items = get_revision_item_map(space.main_revision)
	theirs_items = get_revision_item_map(cr.head_revision)

	# Only load content for keys that actually changed in either branch
	main_changed = changed_doc_keys(base_items, ours_items)
	head_changed = changed_doc_keys(base_items, theirs_items)
	changed_keys = main_changed | head_changed

	base_subset = {k: base_items[k] for k in changed_keys if k in base_items}
	ours_subset = {k: ours_items[k] for k in changed_keys if k in ours_items}
	theirs_subset = {k: theirs_items[k] for k in changed_keys if k in theirs_items}

	base_contents = get_contents_for_items(base_subset)
	ours_contents = get_contents_for_items(ours_subset)
	theirs_contents = get_contents_for_items(theirs_subset)

	# Start with current main state as baseline for merged result
	merged_items: dict[str, dict[str, Any]] = {}
	for key, item in ours_items.items():
		normalized = normalize_item(item)
		if normalized:
			merged_items[key] = normalized

	conflicts = []
	for key in changed_keys:
		base = normalize_item(base_items.get(key))
		ours = normalize_item(ours_items.get(key))
		theirs = normalize_item(theirs_items.get(key))
		base_content = base_contents.get(key, "")
		ours_content = ours_contents.get(key, "")
		theirs_content = theirs_contents.get(key, "")

		result, conflict_type = merge_items(base, ours, theirs, base_content, ours_content, theirs_content)
		if conflict_type:
			conflicts.append(
				{"doc_key": key, "type": conflict_type, "base": base, "ours": ours, "theirs": theirs}
			)
			continue
		if result:
			merged_items[key] = result
		else:
			merged_items.pop(key, None)

	if conflicts:
		# A fresh attempt recomputes every conflict against the current main.
		frappe.db.delete("Wiki Merge Conflict", {"change_request": cr.name})
		for conflict in conflicts:
			conflict_doc = frappe.new_doc("Wiki Merge Conflict")
			conflict_doc.change_request = cr.name
			conflict_doc.doc_key = conflict["doc_key"]
			conflict_doc.conflict_type = conflict["type"]
			conflict_doc.base_payload = conflict["base"]
			conflict_doc.ours_payload = conflict["ours"]
			conflict_doc.theirs_payload = conflict["theirs"]
			conflict_doc.status = "Open"
			conflict_doc.insert(ignore_permissions=True)

		if not frappe.flags.in_test:
			frappe.db.commit()  # nosemgrep: frappe-manual-commit

		frappe.throw(_("Merge conflicts detected"), frappe.ValidationError)

	_fix_orphaned_items(merged_items, ours_items)
	merge_revision = create_merge_revision(cr, merged_items, space.main_revision)

	frappe.flags.in_apply_merge_revision = True
	try:
		_apply_merge_changes_only(space, merge_revision, ours_items)
	finally:
		frappe.flags.in_apply_merge_revision = False

	_finalize_merge(cr, merge_revision)
	return merge_revision.name


def _fix_orphaned_items(
	merged_items: dict[str, dict[str, Any]],
	reference_items: dict[str, dict[str, Any]],
) -> None:
	"""Reparent items whose parent_key points to a doc not in merged_items.

	When a parent is deleted but a child is kept (e.g. conflict resolved as
	'ours'), the child's parent_key still references the deleted doc.  Walk up
	the ancestry chain via *reference_items* until we find a living ancestor
	that exists in merged_items, then update the child's parent_key.
	"""
	existing_keys = set(merged_items)
	for item in merged_items.values():
		parent_key = item.get("parent_key")
		if not parent_key or parent_key in existing_keys:
			continue
		# Walk up ancestry until we find a key present in merged_items
		ancestor = parent_key
		while ancestor and ancestor not in existing_keys:
			ref = reference_items.get(ancestor)
			ancestor = ref.get("parent_key") if ref else None
		item["parent_key"] = ancestor


def _delete_wiki_documents(doc_keys: Iterable[str], key_to_name: dict[str, str], root_doc_key: str) -> None:
	"""Delete Wiki Documents by doc_key, children-first (highest lft first)."""
	delete_docs = []
	for doc_key in doc_keys:
		if doc_key == root_doc_key:
			continue
		if doc_key in key_to_name:
			doc_name = key_to_name[doc_key]
			lft = frappe.db.get_value("Wiki Document", doc_name, "lft") or 0
			delete_docs.append((lft, doc_key, doc_name))
	delete_docs.sort(key=lambda x: x[0], reverse=True)
	for _lft, doc_key, doc_name in delete_docs:
		frappe.delete_doc("Wiki Document", doc_name, force=True)
		del key_to_name[doc_key]


def _reconcile_sort_order(
	new_items: dict[str, dict[str, Any]],
	key_to_name: dict[str, str],
	changed_keys: set[str],
) -> None:
	"""Fix sort_order on unchanged docs that are out of sync with the revision.

	The merge only updates changed items. If sort_order drifted earlier (e.g.
	set_sort_order_for_new_document overriding order_index=0 during a prior
	merge), unchanged items would stay wrong forever. This does a batch fix
	for any remaining mismatches.
	"""
	unchanged_keys = set(new_items) - changed_keys
	if not unchanged_keys:
		return

	doc_names = [key_to_name[k] for k in unchanged_keys if k in key_to_name]
	if not doc_names:
		return

	live_docs = frappe.get_all(
		"Wiki Document",
		fields=["name", "doc_key", "sort_order"],
		filters={"name": ("in", doc_names)},
	)
	live_sort = {doc["doc_key"]: doc for doc in live_docs}

	for doc_key in unchanged_keys:
		if doc_key not in live_sort:
			continue
		expected = new_items[doc_key].get("order_index") or 0
		actual = live_sort[doc_key].get("sort_order") or 0
		if expected != actual:
			frappe.db.set_value(
				"Wiki Document",
				live_sort[doc_key]["name"],
				"sort_order",
				expected,
				update_modified=False,
			)


def _classify_changes(
	prev_items: dict[str, dict[str, Any]],
	new_items: dict[str, dict[str, Any]],
	changed_keys: set[str],
) -> tuple[set[str], set[str], set[str], set[str]]:
	"""Classify changed keys into (content_only, structural, added, deleted)."""
	content_only: set[str] = set()
	structural: set[str] = set()
	added: set[str] = set()
	deleted: set[str] = set()
	metadata_fields = [
		"title",
		"slug",
		"route",
		"parent_key",
		"order_index",
		"is_group",
		"is_published",
		"is_external_link",
		"external_url",
		"is_tab",
		"tab_icon",
	]

	for key in changed_keys:
		prev = prev_items.get(key)
		new = new_items.get(key)

		prev_exists = prev is not None and not prev.get("is_deleted")
		new_exists = new is not None and not new.get("is_deleted")

		if not prev_exists and new_exists:
			added.add(key)
		elif prev_exists and not new_exists:
			deleted.add(key)
		elif prev_exists and new_exists:
			if all(prev.get(f) == new.get(f) for f in metadata_fields):
				content_only.add(key)
			else:
				structural.add(key)

	return content_only, structural, added, deleted


def _apply_merge_changes_only(
	space: Document,
	merge_revision: Document,
	prev_items: dict[str, dict[str, Any]],
) -> None:
	"""Apply only changed documents to the live tree.

	Instead of loading and saving every document, finds the delta between
	prev_items (the old main_revision state) and the merge_revision, then:
	- Deletes removed docs
	- Uses frappe.db.set_value for content-only changes (skips validation)
	- Does full doc.save() only for structural changes and additions
	"""
	new_items = get_revision_item_map(merge_revision.name)
	changed_keys = changed_doc_keys(prev_items, new_items)

	if not changed_keys:
		frappe.db.set_value("Wiki Space", space.name, "main_revision", merge_revision.name)
		return

	root_doc_key = frappe.get_value("Wiki Document", space.root_group, "doc_key")

	root_lft, root_rgt = frappe.get_value("Wiki Document", space.root_group, ["lft", "rgt"])
	space_docs = frappe.get_all(
		"Wiki Document",
		fields=["name", "doc_key"],
		filters=[
			["lft", ">=", root_lft],
			["rgt", "<=", root_rgt],
			["doc_key", "is", "set"],
		],
	)
	key_to_name = {doc["doc_key"]: doc["name"] for doc in space_docs}

	content_only_keys, structural_keys, added_keys, deleted_keys = _classify_changes(
		prev_items, new_items, changed_keys
	)
	full_save_keys = structural_keys | added_keys
	if full_save_keys or deleted_keys:
		lock_wiki_tree()

	# Batch-load content blobs for all non-deleted changed items (1 query)
	need_content_keys = content_only_keys | structural_keys | added_keys
	blob_names: set[str] = set()
	for k in need_content_keys:
		item = new_items.get(k)
		if item and item.get("content_blob"):
			blob_names.add(item["content_blob"])

	blob_contents: dict[str, str] = {}
	if blob_names:
		blobs = frappe.get_all(
			"Wiki Content Blob",
			fields=["name", "content"],
			filters={"name": ("in", list(blob_names))},
		)
		blob_contents = {blob["name"]: blob.get("content") or "" for blob in blobs}

	# Content-only fast path: direct DB update, skip doc.save() validation.
	# Raw set_value skips the on_update hook that queues search re-indexing,
	# so queue the touched documents explicitly.
	content_updated_names = []
	for doc_key in content_only_keys:
		if doc_key not in key_to_name:
			continue
		item = new_items[doc_key]
		content_blob = item.get("content_blob")
		content = blob_contents.get(content_blob, "") if content_blob else ""
		frappe.db.set_value("Wiki Document", key_to_name[doc_key], "content", content)
		content_updated_names.append(key_to_name[doc_key])

	if content_updated_names:
		from wiki.frappe_wiki.doctype.wiki_document.wiki_document import (
			clear_wiki_content_cache,
			touch_space_last_edited,
		)
		from wiki.frappe_wiki.doctype.wiki_document.wiki_sqlite_search import enqueue_reindex

		# Raw set_value above skips on_update, so the rendered-content cache would
		# otherwise keep serving the pre-merge HTML — drop those entries here.
		for name in content_updated_names:
			clear_wiki_content_cache(name)

		enqueue_reindex(content_updated_names)
		touch_space_last_edited(space.name)

	# Structural changes and additions need full save (process in tree order)
	frappe.flags.defer_wiki_nested_set = True
	try:
		left_spaces = _save_changed_documents(
			space, new_items, full_save_keys, key_to_name, root_doc_key, blob_contents
		)
		# Delete AFTER saves — children must be reparented before parents are deleted
		_delete_wiki_documents(deleted_keys, key_to_name, root_doc_key)
	finally:
		frappe.flags.defer_wiki_nested_set = False
	if full_save_keys or deleted_keys:
		for space_name in {space.name, *left_spaces}:
			rebuild_space_nested_set(space_name)

	# Reconcile sort_order for unchanged items whose live value drifted
	_reconcile_sort_order(new_items, key_to_name, changed_keys)

	frappe.db.set_value("Wiki Space", space.name, "main_revision", merge_revision.name)


def _save_changed_documents(
	space: Document,
	new_items: dict[str, dict[str, Any]],
	full_save_keys: set[str],
	key_to_name: dict[str, str],
	root_doc_key: str,
	blob_contents: dict[str, str],
) -> set[str]:
	"""Save added and restructured pages, and return the other spaces any of them were pulled from."""
	left_spaces: set[str] = set()
	if not full_save_keys:
		return left_spaces

	ordered_keys = build_tree_order(new_items)
	for doc_key in ordered_keys:
		if doc_key not in full_save_keys:
			continue

		item = new_items[doc_key]
		if item.get("is_deleted"):
			continue

		parent_name = None
		if doc_key == root_doc_key:
			parent_name = None
		elif item.get("parent_key"):
			parent_name = key_to_name.get(item.get("parent_key"))
		elif space.root_group:
			parent_name = space.root_group

		if doc_key in key_to_name:
			doc = frappe.get_doc("Wiki Document", key_to_name[doc_key])
		else:
			existing_name = frappe.db.get_value("Wiki Document", {"doc_key": doc_key}, "name")
			if existing_name:
				doc = frappe.get_doc("Wiki Document", existing_name)
				if left_space := _get_wiki_space_for_document(existing_name):
					left_spaces.add(left_space)
			else:
				doc = frappe.new_doc("Wiki Document")
				doc.doc_key = doc_key

		doc.title = item.get("title")
		doc.slug = item.get("slug") or cleanup_page_name(item.get("title") or "")
		if item.get("route"):
			doc.route = item["route"]
		doc.is_group = item.get("is_group")
		doc.is_tab = item.get("is_tab")
		doc.tab_icon = item.get("tab_icon")
		doc.is_published = item.get("is_published")
		doc.is_external_link = item.get("is_external_link")
		doc.external_url = item.get("external_url")
		if doc_key == root_doc_key:
			doc.parent_wiki_document = None
		else:
			doc.parent_wiki_document = parent_name or space.root_group
		doc.sort_order = item.get("order_index") or 0

		content_blob = item.get("content_blob")
		doc.content = blob_contents.get(content_blob, "") if content_blob else ""

		if doc.is_new():
			doc.insert()
			key_to_name[doc_key] = doc.name
		else:
			doc.save()

	return left_spaces


def _finalize_merge(cr: Document, merge_revision: Document) -> None:
	"""Update CR status after successful merge."""
	from wiki.frappe_wiki.doctype.wiki_document.wiki_document import clear_wiki_tree_cache

	cr.status = "Merged"
	cr.merge_revision = merge_revision.name
	cr.merged_by = frappe.session.user
	cr.merged_at = now_datetime()
	cr.save()

	# Merge applies rewrite structure/sort_order with raw db writes that skip on_update.
	clear_wiki_tree_cache(cr.wiki_space)
	capture(
		"change_request_merged",
		items=frappe.db.count("Wiki Revision Item", {"revision": cr.head_revision}),
		reviewed=bool(cr.reviewed_by and cr.reviewed_by != cr.owner),
		conflicts=bool(frappe.db.exists("Wiki Merge Conflict", {"change_request": cr.name})),
	)
	_notify_cr_owner(cr, _("Your change request “{0}” was merged.").format(cr.title))


def normalize_item(item: dict[str, Any] | None) -> dict[str, Any] | None:
	if not item or item.get("is_deleted"):
		return None
	return {
		"doc_key": item.get("doc_key"),
		"title": item.get("title"),
		"slug": item.get("slug"),
		"route": item.get("route"),
		"is_group": item.get("is_group"),
		"is_tab": item.get("is_tab"),
		"tab_icon": item.get("tab_icon"),
		"is_published": item.get("is_published"),
		"is_external_link": item.get("is_external_link"),
		"external_url": item.get("external_url"),
		"parent_key": item.get("parent_key"),
		"order_index": item.get("order_index"),
		"content_hash": item.get("content_hash"),
		"content_blob": item.get("content_blob"),
	}


def merge_items(
	base: dict[str, Any] | None,
	ours: dict[str, Any] | None,
	theirs: dict[str, Any] | None,
	base_content: str,
	ours_content: str,
	theirs_content: str,
) -> tuple[dict[str, Any] | None, str | None]:
	if base is None and ours is None and theirs is None:
		return None, None

	if base is None:
		if ours is None:
			return with_content_blob(theirs, theirs_content), None
		if theirs is None:
			return with_content_blob(ours, ours_content), None
		if items_equal(ours, ours_content, theirs, theirs_content):
			return with_content_blob(ours, ours_content), None
		return None, "content"

	# base exists
	if ours is None and theirs is None:
		return None, None
	if ours is None and theirs is not None:
		if items_equal(theirs, theirs_content, base, base_content):
			return None, None
		return None, "content"
	if theirs is None and ours is not None:
		if items_equal(ours, ours_content, base, base_content):
			return None, None
		return None, "content"

	# both ours and theirs exist
	if items_equal(ours, ours_content, theirs, theirs_content):
		return with_content_blob(ours, ours_content), None

	if items_equal(ours, ours_content, base, base_content):
		return with_content_blob(theirs, theirs_content), None
	if items_equal(theirs, theirs_content, base, base_content):
		return with_content_blob(ours, ours_content), None

	# detect tree conflicts separately
	if ours.get("parent_key") != theirs.get("parent_key") or ours.get("order_index") != theirs.get(
		"order_index"
	):
		return None, "tree"
	if conflict_on_metadata(base, ours, theirs):
		return None, "meta"

	normalized_base = normalize_merge_text(base_content)
	normalized_ours = normalize_merge_text(ours_content)
	normalized_theirs = normalize_merge_text(theirs_content)
	merged_content, conflict = merge_content_three_way(normalized_base, normalized_ours, normalized_theirs)
	if conflict:
		return None, "content"

	merged = {
		"doc_key": ours.get("doc_key"),
		"title": resolve_field(base.get("title"), ours.get("title"), theirs.get("title")),
		"slug": resolve_field(base.get("slug"), ours.get("slug"), theirs.get("slug")),
		"route": resolve_field(base.get("route"), ours.get("route"), theirs.get("route")),
		"is_group": resolve_field(base.get("is_group"), ours.get("is_group"), theirs.get("is_group")),
		"is_published": resolve_field(
			base.get("is_published"), ours.get("is_published"), theirs.get("is_published")
		),
		"is_tab": resolve_field(base.get("is_tab"), ours.get("is_tab"), theirs.get("is_tab")),
		"tab_icon": resolve_field(base.get("tab_icon"), ours.get("tab_icon"), theirs.get("tab_icon")),
		"parent_key": ours.get("parent_key"),
		"order_index": ours.get("order_index"),
	}
	return with_content_blob(merged, merged_content), None


def items_equal(
	item_a: dict[str, Any] | None,
	content_a: str,
	item_b: dict[str, Any] | None,
	content_b: str,
) -> bool:
	if item_a is None and item_b is None:
		return True
	if item_a is None or item_b is None:
		return False
	compare_fields = [
		"title",
		"slug",
		"route",
		"is_group",
		"is_published",
		"parent_key",
		"order_index",
		"is_tab",
		"tab_icon",
	]
	for field in compare_fields:
		if item_a.get(field) != item_b.get(field):
			return False
	return content_a == content_b


def conflict_on_metadata(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]) -> bool:
	metadata_fields = ["title", "slug", "route", "is_group", "is_published", "is_tab", "tab_icon"]
	for field in metadata_fields:
		base_value = base.get(field)
		ours_value = ours.get(field)
		theirs_value = theirs.get(field)
		if ours_value == theirs_value:
			continue
		if ours_value == base_value or theirs_value == base_value:
			continue
		return True
	return False


def resolve_field(base_value: Any, ours_value: Any, theirs_value: Any) -> Any:
	if ours_value == theirs_value:
		return ours_value
	if ours_value == base_value:
		return theirs_value
	if theirs_value == base_value:
		return ours_value
	return ours_value


def merge_content_three_way(base: str, ours: str, theirs: str) -> tuple[str, bool]:
	"""Three-way content merge.  Returns (merged_content, has_conflict).

	Strategies tried in order:
	1. Trivial: ours == theirs, or one side == base
	2. Same-length line-by-line merge (rstrip for whitespace tolerance)
	3. Diff-based merge with disjoint-edit detection
	4. If edits overlap -> conflict
	"""
	# 1. Trivial cases
	if ours == theirs:
		return ours, False
	if ours == base:
		return theirs, False
	if theirs == base:
		return ours, False

	# 2. Same-length line-by-line merge with rstrip tolerance
	base_lines = base.splitlines()
	ours_lines = ours.splitlines()
	theirs_lines = theirs.splitlines()

	if len(base_lines) == len(ours_lines) == len(theirs_lines):
		merged: list[str] = []
		for b, o, t in zip(base_lines, ours_lines, theirs_lines, strict=False):
			if o.rstrip() == t.rstrip():
				merged.append(o)
			elif o.rstrip() == b.rstrip():
				merged.append(t)
			elif t.rstrip() == b.rstrip():
				merged.append(o)
			else:
				merged = []
				break
		if merged:
			ending = "\n" if base.endswith("\n") or ours.endswith("\n") or theirs.endswith("\n") else ""
			return "\n".join(merged) + ending, False

	# 3. Diff-based merge with disjoint-edit check
	base_lines_ke = base.splitlines(keepends=True)
	ours_lines_ke = ours.splitlines(keepends=True)
	theirs_lines_ke = theirs.splitlines(keepends=True)

	ours_edits = diff_edits(base_lines_ke, ours_lines_ke)
	theirs_edits = diff_edits(base_lines_ke, theirs_lines_ke)

	if edits_disjoint(ours_edits, theirs_edits):
		merged_lines = apply_edits(base_lines_ke, combine_edits(ours_edits, theirs_edits))
		return "".join(merged_lines), False

	# 4. Edits overlap -> conflict
	return "", True


def normalize_merge_text(content: str) -> str:
	content = (content or "").replace("\r\n", "\n").replace("\r", "\n")
	lines = [line.rstrip() for line in content.split("\n")]
	return "\n".join(lines)


def diff_edits(base_lines: list[str], new_lines: list[str]) -> list[tuple[int, int, list[str]]]:
	import difflib

	matcher = difflib.SequenceMatcher(a=base_lines, b=new_lines)
	edits: list[tuple[int, int, list[str]]] = []
	for tag, i1, i2, j1, j2 in matcher.get_opcodes():
		if tag == "equal":
			continue
		edits.append((i1, i2, new_lines[j1:j2]))
	return edits


def edits_disjoint(
	ours_edits: list[tuple[int, int, list[str]]],
	theirs_edits: list[tuple[int, int, list[str]]],
) -> bool:
	def changed_lines(edits: list[tuple[int, int, list[str]]]) -> set[int]:
		changed: set[int] = set()
		for start, end, _lines in edits:
			if start == end:
				changed.add(start)
			else:
				changed.update(range(start, end))
		return changed

	return changed_lines(ours_edits).isdisjoint(changed_lines(theirs_edits))


def combine_edits(
	ours_edits: list[tuple[int, int, list[str]]],
	theirs_edits: list[tuple[int, int, list[str]]],
) -> list[tuple[int, int, list[str]]]:
	all_edits = ours_edits + theirs_edits
	all_edits.sort(key=lambda edit: (edit[0], edit[1]))
	combined: list[tuple[int, int, list[str]]] = []
	for edit in all_edits:
		if combined and edit[0] == combined[-1][0] and edit[1] == combined[-1][1] and edit[0] == edit[1]:
			if combined[-1][2] == edit[2]:
				continue
		combined.append(edit)
	return combined


def apply_edits(base_lines: list[str], edits: list[tuple[int, int, list[str]]]) -> list[str]:
	result = []
	cursor = 0
	for start, end, replacement in edits:
		if start < cursor:
			continue
		result.extend(base_lines[cursor:start])
		result.extend(replacement)
		cursor = end
	result.extend(base_lines[cursor:])
	return result


def get_contents_for_items(items: dict[str, dict[str, Any]]) -> dict[str, str]:
	blob_names = {item.get("content_blob") for item in items.values() if item.get("content_blob")}
	if not blob_names:
		return {}
	contents = frappe.get_all(
		"Wiki Content Blob",
		fields=["name", "content"],
		filters={"name": ("in", list(blob_names))},
	)
	blob_map = {row["name"]: row.get("content") or "" for row in contents}
	return {key: blob_map.get(item.get("content_blob"), "") for key, item in items.items()}


def with_content_blob(item: dict[str, Any] | None, content: str) -> dict[str, Any] | None:
	if not item:
		return None
	item = dict(item)
	item["content_blob"] = get_or_create_content_blob(content)
	item["content_hash"] = None
	return item


def create_merge_revision(
	cr: Document, merged_items: dict[str, dict[str, Any]], main_revision: str | None
) -> Document:
	return create_revision(
		cr.wiki_space,
		merged_items,
		main_revision,
		change_request=cr.name,
		message=f"Merge {cr.name}",
		is_merge=1,
	)
