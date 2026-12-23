# Copyright (c) 2025, Frappe and contributors
# For license information, please see license.txt

import json
import re
from functools import wraps
from urllib.parse import quote, urlparse

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import pretty_date
from frappe.utils.nestedset import NestedSet, get_descendants_of
from frappe.utils.print_utils import get_print
from frappe.website.page_renderers.base_renderer import BaseRenderer
from frappe.website.utils import clear_cache as clear_website_cache
from frappe.website.website_components.metatags import MetaTags
from werkzeug.wrappers import Response

from wiki.telemetry import capture, reader_config
from wiki.utils import NO_RATE_LIMIT, fingerprint_js_url, see_latest_rows_after_lock_wait, user_cards
from wiki.wiki.markdown import render_markdown, render_markdown_with_toc

WIKI_DOCUMENT_PRINT_FORMAT = "Standard Wiki Document"

# Base path of the editor SPA. The reader refuses it so the two never fight over
# a route, which is why it is deliberately not "wiki" -- that one belongs to the
# user's own spaces. Kept in sync with website_route_rules in hooks.py,
# createWebHistory() in frontend/src/router.js, and APP_BASE in
# e2e/helpers/routes.ts.
APP_ROUTE = "wiki-app"

# Sidebar trees, keyed by the space's root group. The full tree keeps unpublished pages.
WIKI_TREE_CACHE_KEY = "wiki_public_tree"
WIKI_FULL_TREE_CACHE_KEY = "wiki_full_tree"

# Per-document rendered HTML + TOC, keyed by document name.
WIKI_CONTENT_CACHE_KEY = "wiki_rendered_content"

EXTERNAL_LINK_SCHEMES = ("http", "https", "mailto")

# An internal link, `[Label](wiki:<doc_key>)`, as render_markdown emits it.
WIKI_LINK_PATTERN = re.compile(r'<a data-wiki-link="(\w+)"([^>]*)>(.*?)</a>', re.DOTALL)

# Markdown is served under the page's own permissions, so a shared cache must
# never hold it -- the same URL yields 404 for a reader without space access.
# Mirrors what frappe serves the HTML page (frappe/website/utils.py cache_html).
MARKDOWN_CACHE_CONTROL = "private, max-age=300, stale-while-revalidate=10800"

# Mapping of known service domains to icon identifiers
KNOWN_SERVICE_ICONS = {
	"github.com": "github",
	"youtube.com": "youtube",
	"twitter.com": "twitter",
	"x.com": "twitter",
	"linkedin.com": "linkedin",
	"discord.com": "discord",
	"discord.gg": "discord",
	"slack.com": "slack",
	"facebook.com": "facebook",
	"instagram.com": "instagram",
	"reddit.com": "reddit",
}


def process_navbar_items(navbar_items: list) -> list:
	"""
	Process navbar items to add icon detection for known services.

	Args:
	        navbar_items: List of Top Bar Item documents

	Returns:
	        List of processed navbar item dicts with icon info
	"""
	processed = []
	for item in navbar_items:
		icon = None
		if item.url:
			domain = urlparse(item.url).netloc.replace("www.", "")
			for service_domain, icon_name in KNOWN_SERVICE_ICONS.items():
				if service_domain in domain:
					icon = icon_name
					break

		processed.append(
			{
				"label": item.label,
				"url": item.url,
				"icon": icon,
				"open_in_new_tab": item.open_in_new_tab,
				"right": item.right,
			}
		)
	return processed


def slugify_segment(text: str) -> str:
	"""Slugify a single route segment using the app-wide slug rule."""
	return frappe.website.utils.cleanup_page_name(text or "").replace("_", "-")


def sanitize_route(route: str | None) -> str:
	"""Normalize a client-supplied route into a safe `a/b/c` path.

	Routes are author-editable, so they arrive with whatever was typed — leading
	slashes, spaces, casing, empty segments. Each segment goes through the same
	slug rule used to derive routes, so a hand-written route can never produce a
	URL a derived one couldn't.
	"""
	if not route:
		return ""
	segments = (slugify_segment(segment) for segment in route.split("/"))
	return "/".join(segment for segment in segments if segment)


def validate_external_url(url: str | None) -> None:
	# HTML escaping can't stop a `javascript:` href, so only known schemes are allowed.
	if url and urlparse(url.strip()).scheme.lower() not in EXTERNAL_LINK_SCHEMES:
		frappe.throw(_("External links must start with http://, https:// or mailto:"))


def memoize_tree_lookups(method):
	"""Reuse a page's ancestors and space for the length of one render.

	A render asks for them through half a dozen helpers, each a query or two. The
	memo lives only for the call: a cached instance can outlive a move of its
	ancestors, so a longer-lived memo would go stale.
	"""

	@wraps(method)
	def wrapper(self, *args, **kwargs):
		if "_tree_memo" in self.__dict__:
			return method(self, *args, **kwargs)
		self._tree_memo = {}
		try:
			return method(self, *args, **kwargs)
		finally:
			del self._tree_memo

	return wrapper


class WikiDocument(NestedSet):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		content: DF.Code | None
		disable_indexing: DF.Check
		doc_key: DF.Data | None
		is_group: DF.Check
		is_published: DF.Check
		is_tab: DF.Check
		lft: DF.Int
		meta_description: DF.SmallText | None
		meta_image: DF.AttachImage | None
		meta_title: DF.Data | None
		old_parent: DF.Link | None
		parent_wiki_document: DF.Link | None
		rgt: DF.Int
		route: DF.Data | None
		slug: DF.Data | None
		sort_order: DF.Int
		tab_icon: DF.Data | None
		title: DF.SmallText
		wiki_space: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.lock_wiki_space()
		self.set_doc_key()
		self.set_slug()
		self.set_sort_order_for_new_document()
		self.set_route()
		self.remove_leading_slash_from_route()
		self.validate_unique_route_for_leaves()
		if self.has_value_changed("external_url"):
			validate_external_url(self.external_url)
		self.set_boilerplate_content()

	def lock_wiki_space(self):
		# Merges lock the space before its pages, so take locks in the same order.
		if frappe.flags.in_apply_merge_revision:
			return

		from wiki.api.wiki_space import _get_wiki_space_for_document, lock_wiki_space

		space_name = _get_wiki_space_for_document(self.parent_wiki_document or self.name)
		if space_name:
			lock_wiki_space(space_name)

	def on_update(self):
		# Each update_nsm shifts lft/rgt across the whole table; bulk writers renumber once at the end.
		if frappe.flags.defer_wiki_nested_set:
			self.validate_ledger()
			return
		super().on_update()

	def on_trash(self, allow_root_deletion=False):
		if frappe.flags.defer_wiki_nested_set:
			self.validate_if_child_exists()
			return
		super().on_trash(allow_root_deletion)

	def after_insert(self):
		# A space's root group is scaffolding, not something anyone authored.
		if not self.parent_wiki_document:
			return
		capture(
			"document_created",
			kind=self.document_kind(),
			source="git_sync" if getattr(frappe.flags, "in_wiki_git_sync", False) else "editor",
		)

	def document_kind(self) -> str:
		if self.is_external_link:
			return "external_link"
		if self.is_tab:
			return "tab"
		return "group" if self.is_group else "page"

	def validate_unique_route_for_leaves(self):
		"""Ensure no two leaf documents (non-groups) share the same route."""
		if self.is_group or not self.route:
			return

		# The route resolver only serves published local pages, so a draft or an
		# external link can't take a route from anyone.
		if not self.is_published or self.is_external_link:
			return

		# Of the rest, only a save that moves the page onto a route it wasn't already
		# serving can introduce a clash, and merges re-save every document in the space.
		if not any(
			self.has_value_changed(field)
			for field in ("route", "is_group", "is_published", "is_external_link")
		):
			return

		filters = {
			"route": self.route,
			"is_group": 0,
			"name": ("!=", self.name),
		}
		existing = frappe.db.get_value("Wiki Document", filters, "name")
		if existing:
			frappe.throw(
				_("Another page with the route '{0}' already exists: {1}").format(self.route, existing)
			)

	def set_doc_key(self):
		"""Ensure doc_key is set and immutable."""
		if not self.doc_key:
			self.doc_key = frappe.generate_hash(length=12)
			return
		if not self.is_new():
			existing = frappe.db.get_value("Wiki Document", self.name, "doc_key")
			if existing and self.doc_key != existing:
				self.doc_key = existing

	def set_slug(self):
		"""Ensure slug is set for route generation."""
		if not self.slug:
			self.slug = slugify_segment(self.title)

	def set_sort_order_for_new_document(self):
		"""Auto-assign sort_order for new documents to place them at the end of siblings."""
		if not self.is_new():
			return

		if not self.parent_wiki_document:
			return

		# During merge, sort_order is explicitly set from the revision's order_index
		if getattr(frappe.flags, "in_apply_merge_revision", False):
			return

		# Only auto-assign if sort_order is 0 (the default) or None
		# This means the user didn't explicitly set a sort_order
		if self.sort_order not in (None, 0):
			return

		# Get the maximum sort_order among siblings using query builder
		WikiDocument = frappe.qb.DocType("Wiki Document")
		max_sort_order = (
			frappe.qb.from_(WikiDocument)
			.where(WikiDocument.parent_wiki_document == self.parent_wiki_document)
			.select(frappe.query_builder.functions.Max(WikiDocument.sort_order))
		).run(pluck=True)[0]

		# If there are no siblings or max is None, keep sort_order as 0
		if max_sort_order is None:
			self.sort_order = 0
			return

		# Set sort_order to max + 1 to place at the end
		self.sort_order = max_sort_order + 1

	def set_boilerplate_content(self):
		if not self.content and not self.is_group:
			self.content = "Welcome to your new wiki page! Start editing this content to add information, images, and more."

	def set_route(self):
		if not self.route:
			# Build route from ancestor path
			route_parts = []

			# For new documents, get_ancestors() won't work as lft/rgt aren't set yet
			# Use parent_wiki_document to build the ancestor chain
			ancestors = []
			if not self.is_new():
				ancestors = self.get_ancestors()
			else:
				# Build ancestor list by traversing parent_wiki_document
				current_parent = self.parent_wiki_document
				while current_parent:
					ancestors.append(current_parent)
					current_parent = frappe.get_cached_value(
						"Wiki Document", current_parent, "parent_wiki_document"
					)

			# Get Wiki Space route as the base
			root_group = None
			if ancestors:
				root_group = ancestors[-1]
			elif self.parent_wiki_document:
				root_group = self.parent_wiki_document

			if root_group:
				space_route = frappe.get_cached_value("Wiki Space", {"root_group": root_group}, "route")
				if space_route:
					route_parts.append(space_route)

			if ancestors:
				# ancestors are ordered from immediate parent to root
				# Exclude the root group (last item) as it's the Wiki Space root
				for ancestor_name in reversed(ancestors[:-1]):
					ancestor_slug = frappe.get_cached_value("Wiki Document", ancestor_name, "slug")
					if ancestor_slug:
						route_parts.append(ancestor_slug)

			# Add this document's slug
			slug = self.slug or slugify_segment(self.title)
			route_parts.append(slug)

			self.route = "/".join(route_parts)

	def remove_leading_slash_from_route(self):
		if self.route and self.route.startswith("/"):
			self.route = self.route[1 : len(self.route)]

	def get_root_group(self) -> str | None:
		"""Get the root group (Wiki Space root) for this document."""
		ancestors = self.get_ancestors()
		if ancestors:
			return ancestors[-1]
		return self.parent_wiki_document

	def get_ancestors(self) -> list[str]:
		memo = self.__dict__.get("_tree_memo")
		if memo is None:
			return super().get_ancestors()
		if "ancestors" not in memo:
			memo["ancestors"] = super().get_ancestors()
		return memo["ancestors"]

	def get_wiki_space(self) -> dict | None:
		"""Get the Wiki Space this document belongs to."""
		memo = self.__dict__.get("_tree_memo")
		if memo is not None and "wiki_space" in memo:
			return memo["wiki_space"]
		root_group = self.get_root_group()
		# get_cached_value can't cache a lookup by filters, so resolve the name and read by it.
		space_name = root_group and frappe.db.get_value("Wiki Space", {"root_group": root_group}, "name")
		wiki_space = space_name and frappe.get_cached_value(
			"Wiki Space", space_name, ["name", "space_name", "route", "meta_title_suffix"], as_dict=True
		)
		if memo is not None:
			memo["wiki_space"] = wiki_space or None
		return wiki_space or None

	def get_meta_title(self, wiki_space: dict | None) -> str:
		"""The page's <title>: its own meta title, else its title plus the space's suffix.

		The suffix defaults to the space name. A suffix the title already contains is not added again.
		"""
		if self.meta_title:
			return self.meta_title
		wiki_space = wiki_space or {}
		suffix = wiki_space.get("meta_title_suffix") or wiki_space.get("space_name")
		if not suffix or suffix in self.title:
			return self.title
		return f"{self.title} | {suffix}"

	def get_space_name(self) -> str | None:
		return self.wiki_space or (self.get_wiki_space() or {}).get("name")

	def get_edit_link(self) -> str:
		wiki_space = self.get_wiki_space()
		if not wiki_space:
			return ""
		github_url = self._get_github_edit_url(wiki_space.name)
		if github_url is not None:
			return github_url
		return f"/{APP_ROUTE}/spaces/{wiki_space.name}/page/{self.name}?edit=1"

	def _get_github_edit_url(self, space_name: str) -> str | None:
		"""Edit target for a git-synced space: the source file in GitHub's editor.

		None when the space isn't git-synced (caller falls back to the wiki
		editor); empty string when it is synced but this page has no editable
		source file (folder-only groups) — there the Edit button is hidden.
		"""
		from wiki.wiki.git_sync import build_github_edit_url

		space = frappe.get_cached_value(
			"Wiki Space", space_name, ["git_synced", "repo_full_name", "branch"], as_dict=True
		)
		if not space or not space.git_synced:
			return None
		return build_github_edit_url(space.repo_full_name, space.branch, self.source_path)

	def _can_show_edit(self, wiki_space_doc, user=None) -> bool:
		"""Whether to render the reader's Edit button for the current user.

		Shown when the space accepts contributions (anyone, including anonymous
		visitors who then hit the login redirect — unchanged) or when the user has
		write/merge access (managers always see Edit even with contributions off).
		"""
		from wiki.permissions import _space_accepts_contributions, can_write_space
		from wiki.wiki.git_sync import build_github_edit_url

		# Git-synced pages are edited on GitHub (the button links straight there),
		# so wiki-side roles don't apply — but folder-only groups have no source
		# file to edit, hence no button.
		if wiki_space_doc.git_synced:
			return bool(
				build_github_edit_url(wiki_space_doc.repo_full_name, wiki_space_doc.branch, self.source_path)
			)

		# Mirror the backend's contribution gate exactly (it treats a missing/NULL
		# flag as enabled) so the button and the CR endpoints never disagree.
		if _space_accepts_contributions(wiki_space_doc):
			return True
		return can_write_space(wiki_space_doc.name, user)

	def get_switcher_spaces(self, current_space: str) -> list[dict]:
		"""Published spaces the user can read, so the switcher never links to a 404."""
		from wiki.permissions import _accessible_space_names, _is_manager

		filters = {"is_published": 1}
		if not _is_manager():
			filters["name"] = ("in", list(_accessible_space_names()))

		return frappe.get_all(
			"Wiki Space",
			fields=[
				"name",
				"space_name",
				"route",
				"light_mode_logo",
				# The identity fields the switcher's mark resolves
				# through wiki.utils.space_mark -- see spec 03.
				"app_switcher_logo",
				"space_icon",
				"space_color",
				"avatar",
			],
			filters=filters,
			or_filters={"show_in_switcher": 1, "name": current_space},
			order_by="switcher_order asc, space_name asc",
		)

	def check_space_access(self, ptype="read", user=None):
		"""Gate content access by the owning Wiki Space's role configuration.

		On failure we raise a 404 (DoesNotExistError) rather than PermissionError
		so we don't leak the existence of restricted pages to unauthorized users
		(especially anonymous Guests).
		"""
		from wiki.permissions import can_read_space, can_write_space

		space = self.get_space_name()
		if not space:
			# Orphan documents stay readable by all (preserves chromeless pages).
			return

		allowed = can_write_space(space, user) if ptype == "write" else can_read_space(space, user)
		if not allowed:
			frappe.throw(_("Page not found"), frappe.DoesNotExistError)

	def check_guest_access(self):
		"""Backwards-compatible alias: gate read access via the space's role config."""
		self.check_space_access("read")

	def check_published(self):
		if not self.is_published:
			frappe.throw(
				frappe._("Page not found"),
				frappe.DoesNotExistError,
			)

		space = self.get_wiki_space()
		space_doc = None
		if space:
			space_doc = frappe.get_cached_doc("Wiki Space", space["name"])
		if space_doc and not space_doc.is_published:
			frappe.throw(
				frappe._("Page not found"),
				frappe.DoesNotExistError,
			)

	def get_tree_and_navigation(self) -> tuple[list, dict]:
		"""
		Get the wiki tree and adjacent documents for navigation.

		Returns:
		        tuple of (nested_tree, adjacent_docs)
		"""
		root_group = self.get_root_group()
		if not root_group:
			return [], {"prev": None, "next": None}

		nested_tree = get_public_wiki_tree(root_group)
		adjacent_docs = get_adjacent_documents(nested_tree, self.route)

		return nested_tree, adjacent_docs

	def get_folder_name(self) -> str | None:
		"""Title of the folder holding this page; None when it sits directly under the space root."""
		ancestors = self.get_ancestors()
		if len(ancestors) < 2:
			return None
		return frappe.get_cached_value("Wiki Document", ancestors[0], "title")

	@frappe.whitelist()
	def get_breadcrumbs(self) -> dict:
		"""Get the breadcrumb trail for this Wiki Document including space info."""
		ancestors = self.get_ancestors()

		# Build breadcrumb items from ancestors (excluding root)
		breadcrumb_items = []
		for ancestor_name in reversed(ancestors):
			doc = frappe.get_cached_doc("Wiki Document", ancestor_name)
			breadcrumb_items.append(
				{
					"name": doc.name,
					"title": doc.title,
					"is_group": doc.is_group,
				}
			)

		# Get the space that owns this document tree
		wiki_space = self.get_wiki_space()
		space = None
		if wiki_space:
			space = {
				"name": wiki_space.name,
				"space_name": wiki_space.space_name,
				"route": wiki_space.route,
			}

		return {
			"ancestors": breadcrumb_items,
			"space": space,
			"current": {
				"name": self.name,
				"title": self.title,
			},
		}

	def get_rendered_content_and_toc(self) -> tuple[str, list]:
		# The TOC toggle is applied after the cache lookup, so flipping it needs no invalidation.
		rendered_content, toc_headings = get_rendered_content(self.name, self.content or "")
		rendered_content = resolve_wiki_links(rendered_content, self.get_space_name())
		if not frappe.db.get_single_value("Wiki Settings", "enable_table_of_contents"):
			toc_headings = []
		return rendered_content, toc_headings

	@memoize_tree_lookups
	def get_navigation_data(self) -> dict:
		"""What client-side navigation swaps into an already rendered page.

		The sidebar tree and space switcher are already on the page, and on a large
		space they are hundreds of KB, so they stay out of this payload.
		"""
		self.check_space_access("read")
		self.check_published()
		rendered_content, toc_headings = self.get_rendered_content_and_toc()
		_, adjacent_docs = self.get_tree_and_navigation()
		return {
			"title": self.title,
			"route": self.route,
			"rendered_content": rendered_content,
			"toc_headings": toc_headings,
			"raw_markdown": self.content or "",
			"prev_doc": adjacent_docs["prev"],
			"next_doc": adjacent_docs["next"],
			"edit_link": self.get_edit_link(),
			"folder_name": self.get_folder_name(),
			"last_updated": pretty_date(self.modified),
			"last_updated_on": self.get_formatted("modified"),
			"disable_indexing": self.disable_indexing,
		}

	@memoize_tree_lookups
	def get_web_context(self) -> dict:
		"""Get all context needed to render this Wiki Document."""
		self.check_space_access("read")
		self.check_published()
		wiki_space = self.get_wiki_space()

		rendered_content, toc_headings = self.get_rendered_content_and_toc()

		# Ancestor nodes that should be expanded in the sidebar tree on initial render
		expanded_nodes = set(self.get_ancestors()) if self.lft else set()

		# Base context with defaults for orphan documents
		context = {
			"doc": self,
			"title": self.title,
			"route": self.route,
			"wiki_space": None,
			"wiki_spaces_for_switcher": [],
			"navbar_items": [],
			"favicon": None,
			"rendered_content": rendered_content,
			"toc_headings": toc_headings,
			"head_html": frappe.get_cached_value("Wiki Settings", "Wiki Settings", "head_html"),
			"raw_markdown": self.content or "",
			"nested_tree": [],
			"expanded_nodes": expanded_nodes,
			"prev_doc": None,
			"next_doc": None,
			"edit_link": self.get_edit_link(),
			"last_updated": pretty_date(self.modified),
			"last_updated_on": self.get_formatted("modified"),
			"hide_chrome": not wiki_space,
			"can_edit": False,
			"show_ai_actions": False,
			"breadcrumbs": None,
			"disable_indexing": self.disable_indexing,
		}

		metatags = {
			"title": self.get_meta_title(wiki_space),
			"og:site_name": wiki_space.get("space_name") if wiki_space else None,
		}
		if self.meta_description:
			metatags["description"] = self.meta_description

		# An explicit upload always wins; the generated card is the fallback.
		image = self.meta_image or self.get_og_image_url()
		if image:
			metatags["image"] = image
		if not self.meta_image and image:
			from wiki.api.og_image import OG_HEIGHT, OG_WIDTH

			# MetaTags leaves unknown keys alone and meta_block.html emits any
			# "og:"-prefixed key as a property, so these need no framework change.
			metatags["og:image:width"] = str(OG_WIDTH)
			metatags["og:image:height"] = str(OG_HEIGHT)
			metatags["og:image:type"] = "image/jpeg"

		context["metatags"] = {key: value for key, value in metatags.items() if value}
		context["metatags"] = MetaTags(self.route, context).tags
		context["canonical_url"] = frappe.utils.get_url("/" + self.route) if self.route else None

		if not wiki_space:
			return context

		from wiki.permissions import can_read_space

		wiki_space_doc = frappe.get_cached_doc("Wiki Space", wiki_space.name)
		nested_tree, adjacent_docs = self.get_tree_and_navigation()

		context.update(
			{
				"wiki_space": wiki_space_doc,
				"can_edit": self._can_show_edit(wiki_space_doc),
				"show_ai_actions": can_read_space(wiki_space_doc.name, "Guest"),
				"wiki_spaces_for_switcher": self.get_switcher_spaces(wiki_space["name"]),
				"navbar_items": process_navbar_items(wiki_space_doc.navbar_items)
				if wiki_space_doc.navbar_items
				else [],
				"favicon": wiki_space_doc.favicon,
				"nested_tree": nested_tree,
				"expanded_nodes": context["expanded_nodes"]
				| get_expanded_groups(wiki_space_doc, nested_tree),
				"folder_name": self.get_folder_name(),
				"prev_doc": adjacent_docs["prev"],
				"next_doc": adjacent_docs["next"],
				# Escape "<" so user-supplied titles can't close the
				# <script> element the template embeds this JSON into.
				"breadcrumbs": json.dumps(self.get_breadcrumb_list(wiki_space)).replace("<", "\\u003c"),
				"live_reload": self.get_live_reload(wiki_space_doc),
			}
		)

		return context

	def get_live_reload(self, wiki_space_doc) -> dict | None:
		"""In developer mode, a git-synced page reloads itself after each sync, such as a local docs preview."""
		if not frappe.conf.developer_mode or not wiki_space_doc.git_synced:
			return None
		sha = frappe.db.get_value("Wiki Space", wiki_space_doc.name, "last_synced_commit_sha")
		return {"space": wiki_space_doc.name, "sha": sha}

	def get_og_image_url(self) -> str | None:
		"""Path to this page's auto-generated OG card, or None when it has none.

		Returns a path rather than an absolute URL so MetaTags absolutizes it
		through get_url() -- that is what keeps it right on custom domains.
		"""
		from wiki.api.og_image import _og_context, cards_enabled, og_fingerprint

		if self.is_group or self.is_external_link or not self.is_published or not self.route:
			return None
		if not cards_enabled():
			return None
		if not self.get_wiki_space():
			return None

		# `v` only busts scraper/CDN caches; the endpoint recomputes the
		# fingerprint and ignores the param when looking the file up.
		fingerprint = og_fingerprint(_og_context(self))
		return f"/api/method/wiki.api.og_image.og_image?route={quote(self.route)}&v={fingerprint}"

	def get_breadcrumb_list(self, wiki_space: dict) -> dict:
		"""Build a BreadcrumbList JSON-LD payload mirroring the visible reader UI.

		The reader sidebar renders ancestor groups as non-clickable toggle
		buttons (see sidebar_tree.html) -- they never resolve to a served URL.
		Per Google's breadcrumb structured-data rules every item but the last
		needs an `item` URL, so those unlinkable ancestor groups are dropped
		from the trail entirely rather than emitted without one.
		"""
		space_item = {
			"@type": "ListItem",
			"position": 1,
			"name": wiki_space.get("space_name") or wiki_space["name"],
			"item": frappe.utils.get_url("/" + wiki_space["route"]),
		}
		current_item = {
			"@type": "ListItem",
			"position": 2,
			"name": self.title,
		}
		if self.route:
			current_item["item"] = frappe.utils.get_url("/" + self.route)

		return {
			"@context": "https://schema.org",
			"@type": "BreadcrumbList",
			"itemListElement": [space_item, current_item],
		}

	def as_markdown(self) -> str:
		"""The page's markdown source with a YAML frontmatter header.

		Shared by the `.md` route and the `Accept: text/markdown` branch so the
		two representations of a page can never drift.

		Values are serialised with json.dumps -- a JSON string is also a valid
		YAML double-quoted scalar, so quotes and newlines escape correctly
		instead of breaking the header.
		"""
		space = self.get_wiki_space()
		frontmatter = {
			"title": self.meta_title or self.title,
			"description": self.meta_description,
			"space": space.get("space_name") if space else None,
			"url": frappe.utils.get_url("/" + self.route) if self.route else None,
			"updated": frappe.utils.get_datetime(self.modified).strftime("%Y-%m-%d")
			if self.modified
			else None,
		}
		lines = [f"{key}: {json.dumps(value)}" for key, value in frontmatter.items() if value]
		if not lines:
			return self.content or ""

		return "---\n" + "\n".join(lines) + "\n---\n\n" + (self.content or "")

	def before_print(self, print_settings=None):
		"""Render markdown content so the print format can drop it in as HTML."""
		self.rendered_content_for_pdf = render_content_for_pdf(self.content, self.get_space_name())

	@frappe.whitelist()
	def update_meta(
		self,
		meta_title: str | None = None,
		meta_description: str | None = None,
		meta_image: str | None = None,
		disable_indexing: int | None = None,
	) -> None:
		"""Write the fields no change request carries.

		A git-synced page denies every document write, but the repo never carries
		these fields, so a space writer may still set them here.
		"""
		from wiki.permissions import can_write_space

		if not self.wiki_space or not can_write_space(self.wiki_space):
			frappe.throw(_("You don't have permission to edit this page"), frappe.PermissionError)

		values = {
			"meta_title": meta_title,
			"meta_description": meta_description,
			"meta_image": meta_image,
			"disable_indexing": disable_indexing,
		}
		self.update({field: value for field, value in values.items() if value is not None})
		self.save(ignore_permissions=True)

	@frappe.whitelist()
	def get_children_count(self) -> int:
		"""Get the count of children for this Wiki Document that the user can read."""
		descendants = get_descendants_of("Wiki Document", self.name)
		if not descendants:
			return 0

		# Filter to only include documents the user has read permission for
		permitted_descendants = [
			name for name in descendants if frappe.has_permission("Wiki Document", "read", name)
		]
		return len(permitted_descendants)

	@frappe.whitelist()
	def delete_with_children(self) -> dict:
		"""Delete this Wiki Document and all its children."""
		# Check permission on the root document
		if not frappe.has_permission("Wiki Document", "delete", doc=self.name):
			frappe.throw(_("You don't have permission to delete this document"), frappe.PermissionError)

		descendants = get_descendants_of("Wiki Document", self.name)
		child_count = 0

		# Check delete permission on all descendants before deleting any
		if descendants:
			for child_name in descendants:
				if not frappe.has_permission("Wiki Document", "delete", doc=child_name):
					frappe.throw(
						_("You don't have permission to delete child document: {0}").format(child_name),
						frappe.PermissionError,
					)
			child_count = len(descendants)

		# Delete all descendants first (NestedSet requires this)
		# Use frappe.get_doc().delete() to enforce permission checks
		if descendants:
			for child_name in reversed(descendants):
				child_doc = frappe.get_doc("Wiki Document", child_name)
				child_doc.delete()

		# Delete the document itself
		frappe.delete_doc("Wiki Document", self.name)

		return {"deleted": self.name, "children_deleted": child_count}


class WikiDocumentRenderer(BaseRenderer):
	def can_render(self) -> bool:
		if self.path == APP_ROUTE or self.path.startswith(APP_ROUTE + "/"):
			return False

		# Prefer a published content page at this route. A root README/index is
		# routed at the space route itself, so this also serves /<space>/ — winning
		# over the same-route root group, which only redirects to its first child.
		leaf = frappe.db.get_value(
			"Wiki Document",
			{"route": self.path, "is_group": 0, "is_published": 1, "is_external_link": 0},
			"name",
		)
		if leaf:
			self.wiki_doc_name = leaf
			return True

		# A group / Wiki Space route with no page of its own: redirect to the first
		# page in sidebar order (sort_order at each level), so the space URL lands
		# on the same document the sidebar shows first.
		landing_route = get_landing_redirect_for_route(self.path)
		if landing_route:
			redirect_to_landing_page("/" + landing_route)

		return False

	def render(self):
		doc = frappe.get_cached_doc("Wiki Document", self.wiki_doc_name)

		# Return plain markdown for AI agents and other markdown-aware clients
		accept = frappe.request.headers.get("Accept", "")
		if "text/markdown" in accept:
			doc.check_space_access("read")
			doc.check_published()
			response = build_markdown_response(doc)
			response.headers["Vary"] = "Accept"
			return response

		context = doc.get_web_context()

		csrf_token = frappe.sessions.get_csrf_token()
		frappe.db.commit()  # nosemgrep

		context["csrf_token"] = csrf_token
		context["enable_view_tracking"] = frappe.get_website_settings("enable_view_tracking")
		context["fingerprint_js_url"] = fingerprint_js_url()
		context["telemetry"] = reader_config()

		# The template is a literal path owned by this app; only the context varies.
		html = frappe.render_template("templates/wiki/document.html", context)  # nosemgrep: frappe-ssti
		response = self.build_response(html)
		# This URL has two representations, so every response from it -- HTML
		# included -- has to tell caches which header picked this one.
		response.headers["Vary"] = "Accept"
		return response


def build_markdown_response(doc) -> Response:
	"""A raw werkzeug markdown response for a Wiki Document.

	Raw rather than build_response: that attaches X-Page-Name and asset-preload
	headers, which mean nothing on plain text (same reasoning as
	wiki/api/og_image.py).

	Callers are responsible for the access checks -- this only formats.
	"""
	response = Response()
	response.data = doc.as_markdown()
	response.headers["Content-Type"] = "text/markdown; charset=utf-8"
	response.headers["Cache-Control"] = MARKDOWN_CACHE_CONTROL
	if doc.disable_indexing:
		response.headers["X-Robots-Tag"] = "noindex"
	return response


def build_nested_wiki_tree(documents: list[str]):
	# Create a mapping of document name to document data
	wiki_documents = frappe.db.get_all(
		"Wiki Document",
		fields=[
			"name",
			"title",
			"is_group",
			"parent_wiki_document",
			"route",
			"sort_order",
			"is_external_link",
			"external_url",
		],
		filters={"name": ("in", documents)},
		or_filters={"is_published": 1, "is_group": 1},
		order_by="lft asc",
	)

	doc_map = {doc["name"]: {**doc, "children": []} for doc in wiki_documents}

	# Find root nodes and build the tree
	root_nodes = []

	for doc in wiki_documents:
		parent_name = doc["parent_wiki_document"]

		# If parent exists in our dataset, add as child
		if parent_name and parent_name in doc_map:
			doc_map[parent_name]["children"].append(doc_map[doc["name"]])
		else:
			# This is a root node (parent not in our dataset)
			root_nodes.append(doc_map[doc["name"]])

	# Sort children by sort_order at each level
	def sort_children(nodes):
		nodes.sort(key=lambda x: (x.get("sort_order") or 0, x["name"]))
		for node in nodes:
			if node["children"]:
				sort_children(node["children"])

	sort_children(root_nodes)

	# Remove empty groups recursively
	def remove_empty_groups(nodes):
		filtered_nodes = []
		for node in nodes:
			if node["is_group"]:
				# Recursively filter children first
				node["children"] = remove_empty_groups(node["children"])
				# Only include group if it has children with content
				if has_published_content(node):
					filtered_nodes.append(node)
			else:
				# Include non-group nodes (they are already published due to DB filtering)
				filtered_nodes.append(node)
		return filtered_nodes

	def has_published_content(node):
		# If it's not a group, it has content (already filtered to be published at DB level)
		if not node["is_group"]:
			return True

		# If it's a group, check if any of its children have content
		if node["is_group"]:
			for child in node["children"]:
				if has_published_content(child):
					return True

		return False

	return remove_empty_groups(root_nodes)


def get_public_wiki_tree(root_group: str) -> list:
	"""Return the published sidebar tree for a root group, cached in Redis.

	The cache is invalidated on any change to the space's documents (see
	clear_wiki_tree_cache), so a hit always reflects the committed tree.
	"""
	tree = frappe.cache().hget(WIKI_TREE_CACHE_KEY, root_group)
	if tree is None:
		descendants = get_descendants_of("Wiki Document", root_group, ignore_permissions=True)
		tree = build_nested_wiki_tree(descendants)
		frappe.cache().hset(WIKI_TREE_CACHE_KEY, root_group, tree)
	return tree


def get_rendered_content(doc_name: str, content: str) -> tuple[str, list]:
	"""Rendered HTML + TOC headings for a document's markdown, cached in Redis.

	render_markdown_with_toc is a pure function of `content`, so the entry is
	keyed by document name and dropped whenever the document's content is saved
	or the document is deleted (see on_wiki_document_update / _trash) — the same
	writes that already invalidate the tree. The Wiki Settings TOC toggle is
	applied by the caller after this lookup, so flipping it needs no invalidation.
	"""
	cached = frappe.cache().hget(WIKI_CONTENT_CACHE_KEY, doc_name)
	if cached is not None:
		return cached["html"], cached["toc"]
	html, toc = render_markdown_with_toc(content or "")
	frappe.cache().hset(WIKI_CONTENT_CACHE_KEY, doc_name, {"html": html, "toc": toc})
	return html, toc


def render_content_for_pdf(content: str | None, wiki_space: str | None) -> str:
	return resolve_wiki_links(render_markdown(content or ""), wiki_space)


def resolve_wiki_links(html: str, wiki_space: str | None) -> str:
	"""Point each internal link (`data-wiki-link`) at the target page's current route.

	Runs after the render cache, so a page that moves or is unpublished never
	leaves stale links in other pages' cached HTML. A link to a page that isn't
	live renders as its plain label rather than a dead link.

	Only pages in `wiki_space`, the linking page's own space, resolve. Access is
	granted per space, so a reader of this page can read those; a page in
	another space may be one they are not allowed to see, route included.
	"""
	doc_keys = {doc_key for doc_key, _attrs, _label in WIKI_LINK_PATTERN.findall(html)}
	if not doc_keys:
		return html

	routes = {}
	if wiki_space:
		routes = dict(
			frappe.get_all(
				"Wiki Document",
				filters={
					"doc_key": ("in", doc_keys),
					"wiki_space": wiki_space,
					"is_published": 1,
					"is_group": 0,
					"is_external_link": 0,
				},
				fields=["doc_key", "route"],
				as_list=True,
			)
		)

	def replace(match):
		doc_key, attrs, label = match.groups()
		if not routes.get(doc_key):
			return label
		return f'<a href="/{quote(routes[doc_key])}"{attrs}>{label}</a>'

	return WIKI_LINK_PATTERN.sub(replace, html)


def clear_wiki_content_cache(doc_name: str | None = None):
	"""Drop the rendered-content cache — one document's entry, or all of it.

	Immediate + after-commit, mirroring clear_wiki_tree_cache: the immediate
	clear serves the current process, the after-commit clear closes the race
	where another worker re-caches pre-commit content before the transaction lands.
	"""
	cache = frappe.cache()
	if doc_name:
		cache.hdel(WIKI_CONTENT_CACHE_KEY, doc_name)
		frappe.db.after_commit.add(lambda: frappe.cache().hdel(WIKI_CONTENT_CACHE_KEY, doc_name))
	else:
		cache.delete_value(WIKI_CONTENT_CACHE_KEY)
		frappe.db.after_commit.add(lambda: frappe.cache().delete_value(WIKI_CONTENT_CACHE_KEY))


def redirect_to_landing_page(location: str):
	"""302, not 301: the landing page moves whenever the sidebar is reordered."""
	frappe.flags.redirect_location = location
	raise frappe.Redirect(302)


def get_expanded_groups(wiki_space, nested_tree: list) -> set[str]:
	"""Every group in the tree when the space's `.wiki.yml` sets `expand_sidebar: true`, else none."""
	config = json.loads(wiki_space.wiki_config or "{}")
	if config.get("expand_sidebar") is not True:
		return set()

	groups = set()
	pending = list(nested_tree)
	while pending:
		node = pending.pop()
		if node.get("is_group"):
			groups.add(node["name"])
			pending.extend(node.get("children") or [])
	return groups


def get_landing_redirect_for_route(route: str) -> str | None:
	"""Landing route for a group / Wiki Space URL, never the route itself.

	It can be: the leaf lookup reads the live table, the landing page comes from
	the cached tree, and a same-route index leaf makes them disagree.
	"""
	first_page = get_landing_page_for_route(route)
	if not first_page or first_page["route"] == route:
		return None
	return first_page["route"]


def get_landing_page_for_route(route: str) -> dict | None:
	"""The page a group / Wiki Space route should redirect to, for this user.

	Returns None when the caller may not read the owning space. The check has to
	happen *before* the redirect: a Location header naming the space's first
	page would hand a private route to a visitor who is then 404'd when they
	follow it.
	"""
	from wiki.permissions import can_read_space

	group = frappe.db.get_value(
		"Wiki Document", {"route": route, "is_group": 1}, ["name", "wiki_space"], as_dict=True
	)
	if group:
		root_group, space = group.name, group.wiki_space
	else:
		space_doc = frappe.db.get_value(
			"Wiki Space", {"route": route, "is_published": 1}, ["name", "root_group"], as_dict=True
		)
		if not space_doc:
			return None
		root_group, space = space_doc.root_group, space_doc.name

	# An orphan group belongs to no space and stays readable by all, matching
	# check_space_access.
	if space and not can_read_space(space):
		return None

	return get_first_published_page(root_group) if root_group else None


def get_noindex_documents() -> set[str]:
	"""Names of every page hidden from search engines."""
	return set(frappe.get_all("Wiki Document", filters={"disable_indexing": 1}, pluck="name"))


def get_first_published_page(root_group: str) -> dict | None:
	"""First non-group, non-external page in sidebar order — the document a
	space URL should land on. Walks the same tree the sidebar renders, so the
	two can't disagree."""
	return first_published_leaf(get_public_wiki_tree(root_group))


def first_published_leaf(nodes: list) -> dict | None:
	"""First non-group, non-external page in sidebar order within `nodes`."""
	for node in nodes:
		if not node["is_group"] and not node.get("is_external_link"):
			return node
		found = first_published_leaf(node["children"])
		if found:
			return found
	return None


def clear_wiki_tree_cache(*spaces: str | None):
	"""Drop the cached sidebar trees of `spaces`.

	A move stales two trees, so callers pass both the old and the new space.
	Cleared again after commit to close the race where another worker
	re-caches from pre-commit DB state.
	"""
	from wiki.wiki.crawler_cache import clear_crawler_cache

	root_groups = [
		root_group
		for space in set(spaces)
		if space and (root_group := frappe.get_cached_value("Wiki Space", space, "root_group"))
	]
	if root_groups:

		def clear():
			# v15's RedisWrapper.hdel takes a single field.
			for key in (WIKI_TREE_CACHE_KEY, WIKI_FULL_TREE_CACHE_KEY):
				for root_group in root_groups:
					frappe.cache().hdel(key, root_group)

		clear()
		frappe.db.after_commit.add(clear)

	# llms.txt and sitemap.xml are built from this same tree, so they go stale
	# at exactly the same moments.
	clear_crawler_cache()


@frappe.whitelist()
def get_breadcrumbs(name: str) -> dict:
	"""Get the breadcrumb trail for a Wiki Document including space info."""
	doc = frappe.get_cached_doc("Wiki Document", name)
	doc.check_permission("read")
	return doc.get_breadcrumbs()


@frappe.whitelist(methods=["GET"])
def get_page_html(name: str) -> dict:
	"""Rendered HTML and outline for the app's read mode.

	Includes unpublished pages, since space readers see them in the app.
	The outline ignores the reader's TOC setting, like the editor.
	"""
	doc = frappe.get_cached_doc("Wiki Document", name)
	doc.check_permission("read")
	html, toc = get_rendered_content(doc.name, doc.content or "")
	return {
		"html": resolve_wiki_links(html, doc.get_space_name()),
		"toc": toc,
		"modified": doc.modified,
		"modified_by": doc.modified_by,
	}


@frappe.whitelist(methods=["GET"])
def get_last_editor(name: str) -> dict:
	"""Name and image of whoever last changed the page."""
	doc = frappe.get_cached_doc("Wiki Document", name)
	doc.check_permission("read")
	return user_cards({doc.modified_by})[doc.modified_by]


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"], **NO_RATE_LIMIT)  # nosemgrep: guest-whitelisted-method  # fmt: skip
def get_page_data(route: str) -> dict:
	"""Page data for client-side navigation between pages of an already rendered space."""
	doc_name = frappe.db.get_value(
		"Wiki Document", {"route": route, "is_published": 1, "is_external_link": 0}, "name"
	)
	if not doc_name:
		frappe.throw(frappe._("Page not found"), frappe.DoesNotExistError)

	doc = frappe.get_cached_doc("Wiki Document", doc_name)
	return doc.get_navigation_data()


@frappe.whitelist(allow_guest=True, methods=["GET"])  # nosemgrep: guest-whitelisted-method
@rate_limit(limit=100, seconds=10 * 60)
def download_pdf(route: str):
	doc_name = frappe.db.get_value(
		"Wiki Document", {"route": route, "is_group": 0, "is_external_link": 0}, "name"
	)
	if not doc_name:
		frappe.throw(_("Page not found"), frappe.DoesNotExistError)

	doc = frappe.get_cached_doc("Wiki Document", doc_name)
	doc.check_space_access("read")
	doc.check_published()
	space = doc.get_space_name()
	if space and not frappe.get_cached_value("Wiki Space", space, "allow_pdf_download"):
		frappe.throw(_("PDF download is turned off for this space"), frappe.PermissionError)

	# Guests can't print by default; we've already authorized them above via check_space_access.
	frappe.local.flags.ignore_print_permissions = True
	try:
		pdf_file = get_print(
			doctype="Wiki Document",
			print_format=WIKI_DOCUMENT_PRINT_FORMAT,
			doc=doc,
			as_pdf=True,
			no_letterhead=1,
		)
	finally:
		frappe.local.flags.ignore_print_permissions = False

	# Named after the URL the reader downloaded from. The slug can lag behind a route edited since.
	frappe.local.response.filename = f"{route.rsplit('/', 1)[-1]}.pdf"
	frappe.local.response.filecontent = pdf_file
	frappe.local.response.content_type = "application/pdf"
	frappe.local.response.type = "download"


def on_wiki_document_update(doc, method):
	"""Stamp the owning Wiki Space and sync desk edits to the revision system."""
	from wiki.api.og_image import enqueue_og_warmup
	from wiki.frappe_wiki.doctype.wiki_revision.wiki_revision import REVISION_FIELDS

	previous = doc.get_doc_before_save()
	moved = previous and previous.parent_wiki_document != doc.parent_wiki_document
	space = stamp_wiki_space_subtree(doc.name) if moved else stamp_wiki_space(doc)
	touch_space_last_edited(space)
	# A save that changes no snapshotted field would only produce an identical revision.
	if any(doc.has_value_changed(field) for field in REVISION_FIELDS):
		_sync_document_to_revision(doc)
	_clear_stale_website_cache(doc)
	# A move also stales the tree of the space the page left.
	clear_wiki_tree_cache(space, previous and previous.wiki_space)
	if doc.has_value_changed("content"):
		clear_wiki_content_cache(doc.name)
	_drop_from_search_index_on_unpublish(doc)
	enqueue_og_warmup(doc)


def _drop_from_search_index_on_unpublish(doc):
	from wiki.frappe_wiki.doctype.wiki_document.wiki_sqlite_search import remove_docs_from_index

	if doc.has_value_changed("is_published") and not doc.is_published:
		# The index lives in a separate SQLite file, outside this transaction.
		# Deferring until after commit keeps the row when the save rolls back;
		# on rollback the callback queue is discarded.
		docname = doc.name
		frappe.db.after_commit.add(lambda: remove_docs_from_index([docname]))


def stamp_wiki_space(doc):
	"""Denormalize the owning Wiki Space onto a single document.

	Covers normal desk edits, clones, and merge-created documents (all of which
	insert/save and trigger on_update). Reorders use raw db.set_value and are
	re-stamped separately via stamp_wiki_space_subtree.
	"""
	from wiki.api.wiki_space import _get_wiki_space_for_document

	space_name = _get_wiki_space_for_document(doc.name)
	if doc.get("wiki_space") != space_name:
		frappe.db.set_value("Wiki Document", doc.name, "wiki_space", space_name, update_modified=False)
	return space_name


def touch_space_last_edited(space_name: str | None):
	"""Record that a page in `space_name` just changed.

	The sidebar orders spaces by this, so it has to move on every path that
	changes a page: desk and editor saves come through on_update, deletions
	through on_trash, and content-only merges call it directly because they
	write with raw set_value. The space's own `modified` is left alone -- a page
	edit is not an edit of the space's settings.
	"""
	if not space_name:
		return
	frappe.db.set_value("Wiki Space", space_name, "last_edited", frappe.utils.now(), update_modified=False)


def stamp_wiki_space_subtree(root_doc_name):
	"""Re-stamp wiki_space on a document and all its descendants (after a move)."""
	from wiki.api.wiki_space import _get_wiki_space_for_document

	space_name = _get_wiki_space_for_document(root_doc_name)
	names = [root_doc_name, *get_descendants_of("Wiki Document", root_doc_name, ignore_permissions=True)]
	for name in names:
		frappe.db.set_value("Wiki Document", name, "wiki_space", space_name, update_modified=False)
	return space_name


def lock_wiki_tree() -> None:
	see_latest_rows_after_lock_wait()
	frappe.db.get_value("DocType", "Wiki Document", "name", for_update=True)


def rebuild_space_nested_set(space_name: str) -> None:
	"""Renumber one space's lft/rgt from parent links, after writes under `defer_wiki_nested_set`.

	Frappe's rebuild_tree renumbers every space in the table. Here only this
	space is renumbered, and the spaces after it shift by its change in size.
	"""
	WikiDocument = frappe.qb.DocType("Wiki Document")
	root_group = frappe.db.get_value("Wiki Space", space_name, "root_group")
	# Locks the root row, so a concurrent insert in an earlier space cannot shift this space mid-rebuild.
	root_lft, root_rgt = frappe.db.get_value("Wiki Document", root_group, ["lft", "rgt"], for_update=True)

	# Pages added or moved in during the bulk write have no lft in range yet, but carry the space stamp.
	rows = (
		frappe.qb.from_(WikiDocument)
		.select(
			WikiDocument.name,
			WikiDocument.parent_wiki_document,
			WikiDocument.old_parent,
			WikiDocument.sort_order,
			WikiDocument.lft,
			WikiDocument.rgt,
		)
		.where(WikiDocument.lft.between(root_lft, root_rgt) | (WikiDocument.wiki_space == space_name))
		.for_update()
		.run(as_dict=True)
	)
	children = {}
	for row in sorted(rows, key=lambda row: (row.sort_order or 0, row.name)):
		children.setdefault(row.parent_wiki_document, []).append(row)

	numbers = {}
	new_root_rgt = _number_subtree(root_group, root_lft, children, numbers)

	updates = {}
	for row in rows:
		if row.name not in numbers:
			continue
		# update_nsm keeps old_parent equal to the parent; a stale one turns the next save into a move.
		new = {**numbers[row.name], "old_parent": row.parent_wiki_document or ""}
		current = {"lft": row.lft, "rgt": row.rgt, "old_parent": row.old_parent or ""}
		# A page moved in from a later space is about to be shifted, so its current lft is no guide.
		if row.lft > root_rgt or current != new:
			updates[row.name] = new

	if shift := new_root_rgt - root_rgt:
		(
			frappe.qb.update(WikiDocument)
			.set(WikiDocument.lft, WikiDocument.lft + shift)
			.set(WikiDocument.rgt, WikiDocument.rgt + shift)
			.where(WikiDocument.lft > root_rgt)
			.run()
		)
	frappe.db.bulk_update("Wiki Document", updates, update_modified=False)
	frappe.clear_document_cache("Wiki Document")


def _number_subtree(name: str, left: int, children: dict, numbers: dict) -> int:
	right = left + 1
	for child in children.get(name, []):
		right = _number_subtree(child.name, right, children, numbers) + 1
	numbers[name] = {"lft": left, "rgt": right}
	return right


def on_wiki_document_trash(doc, method):
	"""Sync desk deletions to the revision system."""
	touch_space_last_edited(doc.get("wiki_space"))
	_sync_document_to_revision(doc)
	_clear_stale_website_cache(doc, deleted=True)
	clear_wiki_tree_cache(doc.get("wiki_space"))
	clear_wiki_content_cache(doc.name)
	_drop_generated_og_cards(doc)


def _drop_generated_og_cards(doc):
	"""Unlink this document's generated OG cards from public/files.

	Deferred like the search-index drop: the files live outside the
	transaction, so a rollback must not take live cards with it.
	"""
	from wiki.api.og_image import clear_cached_cards

	doc_key = doc.doc_key
	if not doc_key:
		return
	frappe.db.after_commit.add(lambda: clear_cached_cards(doc_key))


def _clear_stale_website_cache(doc, deleted=False):
	"""Invalidate Frappe's website caches for this document's routes.

	Frappe remembers every guest URL that 404'd (the ``website_404`` cache) and
	short-circuits all later requests to it, so a page published or renamed
	after its URL was ever visited keeps returning 404 until the cache is
	invalidated. ``clear_website_cache`` drops the whole ``website_404`` map
	along with the routing caches for the given path.

	The immediate clear serves the current process; the after-commit clear
	closes the race where another worker re-caches a 404 from pre-commit DB
	state between our clear and the transaction commit.
	"""
	route_affecting_fields = ("route", "is_published", "is_external_link")
	if not deleted and not any(doc.has_value_changed(f) for f in route_affecting_fields):
		return

	before = doc.get_doc_before_save()
	routes = {doc.route, before.route if before else None} - {None, ""}
	if not routes:
		return

	for route in routes:
		clear_website_cache(route)
	frappe.db.after_commit.add(lambda routes=routes: [clear_website_cache(route) for route in routes])


def _sync_document_to_revision(doc):
	"""Find the owning Wiki Space and queue a refresh of its main_revision.

	Skips when called during merge or reorder — those flows manage revisions
	themselves via guard flags.
	"""
	if getattr(frappe.flags, "in_apply_merge_revision", False):
		return
	if getattr(frappe.flags, "in_reorder_wiki_documents", False):
		return

	from wiki.api.wiki_space import _get_wiki_space_for_document, queue_main_revision_sync

	space_name = _get_wiki_space_for_document(doc.name)
	if not space_name:
		return

	queue_main_revision_sync(space_name)


def get_adjacent_documents(nested_tree: list, current_route: str) -> dict:
	"""
	Get the previous and next documents based on the flattened tree order.
	Only returns non-group documents (actual pages).

	Args:
	        nested_tree: The nested tree structure from build_nested_wiki_tree
	        current_route: The route of the current document

	Returns:
	        dict with 'prev' and 'next' keys, each containing {title, route} or None
	"""

	def flatten_tree(nodes: list) -> list:
		"""Flatten the nested tree into a list of non-group documents in order."""
		result = []
		for node in nodes:
			if not node.get("is_group"):
				result.append({"title": node["title"], "route": node["route"]})
			if node.get("children"):
				result.extend(flatten_tree(node["children"]))
		return result

	flat_list = flatten_tree(nested_tree)

	# Find current document index
	current_index = None
	for i, doc in enumerate(flat_list):
		if doc["route"] == current_route:
			current_index = i
			break

	result = {"prev": None, "next": None}

	if current_index is not None:
		if current_index > 0:
			result["prev"] = flat_list[current_index - 1]
		if current_index < len(flat_list) - 1:
			result["next"] = flat_list[current_index + 1]

	return result
