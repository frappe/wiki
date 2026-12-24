# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""The whole space as one PDF, built in the background and cached on disk.

The cache file is named by a fingerprint of everything the PDF shows, so any
change to the space's pages points readers at a new file. There is no
invalidation hook to forget: a stale file is simply never looked up again.
"""

import glob
import hashlib
import json
import os

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import format_datetime
from frappe.utils.print_utils import get_print

import wiki
from wiki.permissions import can_read_space

WIKI_SPACE_PRINT_FORMAT = "Standard Wiki Space"
CACHE_DIR_NAME = "wiki-space-pdf"
FAILURE_TTL = 600
# The reader stops polling after 10 minutes.
BUILD_TTL = 600


def space_outline(space) -> tuple[list[dict], list[dict]]:
	"""The contents list and the pages, both in sidebar order."""
	from wiki.frappe_wiki.doctype.wiki_document.wiki_document import get_public_wiki_tree

	contents, pages = [], []

	def walk(nodes, trail, depth):
		for node in nodes:
			if node["is_external_link"]:
				continue
			entry = {"title": node["title"], "depth": depth, "route": node["route"]}
			contents.append(entry)
			if node["is_group"]:
				walk(node["children"], [*trail, node["title"]], depth + 1)
			else:
				entry["anchor"] = f"page-{node['name']}"
				pages.append({"name": node["name"], "trail": trail, **entry})

	if space.root_group:
		walk(get_public_wiki_tree(space.root_group), [space.space_name], 0)
	return contents, pages


def _page_rows(pages: list[dict], fields: list[str]) -> dict:
	rows = frappe.get_all(
		"Wiki Document", filters={"name": ("in", [page["name"] for page in pages])}, fields=["name", *fields]
	)
	return {row.name: row for row in rows}


def space_fingerprint(space) -> str:
	contents, pages = space_outline(space)
	modified = {name: str(row.modified) for name, row in _page_rows(pages, ["modified"]).items()}
	payload = json.dumps([wiki.__version__, space.space_name, contents, modified], sort_keys=True)
	return hashlib.sha256(payload.encode()).hexdigest()[:16]


def collect_pdf_pages(space) -> tuple[list[dict], list[dict]]:
	from wiki.frappe_wiki.doctype.wiki_document.wiki_document import render_content_for_pdf

	contents, pages = space_outline(space)
	rows = _page_rows(pages, ["content", "modified"])
	for page in pages:
		row = rows[page["name"]]
		page["modified"] = format_datetime(row.modified)
		page["html"] = render_content_for_pdf(row.content, space.name)
	return contents, pages


def _space_key(space_name: str) -> str:
	# Spaces can be renamed to anything, so the name never goes into a path as is.
	return hashlib.sha256(space_name.encode()).hexdigest()[:16]


def _cache_dir() -> str:
	path = frappe.get_site_path("private", "files", CACHE_DIR_NAME)
	os.makedirs(path, exist_ok=True)
	return path


def _cache_path(space_name: str, fingerprint: str) -> str:
	return os.path.join(_cache_dir(), f"{_space_key(space_name)}-{fingerprint}.pdf")


def _space_files(space_name: str) -> list[str]:
	return glob.glob(os.path.join(_cache_dir(), f"{_space_key(space_name)}-*.pdf"))


def clear_space_pdfs(space_name: str, keep: str | None = None) -> None:
	for path in _space_files(space_name):
		if path != keep:
			try:
				os.unlink(path)
			except OSError:
				pass


def _failure_key(space_name: str, fingerprint: str) -> str:
	return f"wiki_space_pdf_failed:{space_name}:{fingerprint}"


def _claim_build(space_name: str, fingerprint: str) -> bool:
	"""True for the one request that should queue this build."""
	# Not enqueue(deduplicate=True): two readers clicking at once both delete the old job, and one gets a 500.
	cache = frappe.cache()
	key = cache.make_key(f"wiki_space_pdf_queued:{space_name}:{fingerprint}")
	return bool(cache.set(key, 1, nx=True, ex=BUILD_TTL))


def build_space_pdf(space: str) -> None:
	space_doc = frappe.get_doc("Wiki Space", space)
	fingerprint = space_fingerprint(space_doc)
	path = _cache_path(space, fingerprint)
	if os.path.exists(path):
		return

	# Readers are authorized by download_space_pdf; print permissions are a desk concept.
	frappe.local.flags.ignore_print_permissions = True
	try:
		pdf = get_print(
			doctype="Wiki Space",
			print_format=WIKI_SPACE_PRINT_FORMAT,
			doc=space_doc,
			as_pdf=True,
			no_letterhead=1,
		)
	except Exception:
		frappe.cache().set_value(_failure_key(space, fingerprint), 1, expires_in_sec=FAILURE_TTL)
		frappe.log_error("Wiki space PDF build failed")
		return
	finally:
		frappe.local.flags.ignore_print_permissions = False

	# Through a temp file, so a concurrent download never reads a half-written PDF.
	tmp = f"{path}.tmp-{frappe.generate_hash(length=8)}"
	# `path` comes from _cache_path, built only from our own sha256 digests.
	# nosemgrep: frappe-security-file-traversal
	with open(tmp, "wb") as f:
		f.write(pdf)
	os.replace(tmp, path)
	clear_space_pdfs(space, keep=path)


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
# The reader polls every 2 seconds, so this covers 20 readers waiting behind one IP.
@rate_limit(limit=600, seconds=60)
def download_space_pdf(space: str):
	"""The space's PDF when it is ready. Otherwise queue a build and answer 202."""
	space_doc = frappe.get_cached_doc("Wiki Space", space)
	if not space_doc.is_published or not can_read_space(space_doc.name):
		frappe.throw(_("Space not found"), frappe.DoesNotExistError)
	if not space_doc.allow_pdf_download:
		frappe.throw(_("PDF download is turned off for this space"), frappe.PermissionError)

	fingerprint = space_fingerprint(space_doc)
	path = _cache_path(space_doc.name, fingerprint)
	if os.path.exists(path):
		# nosemgrep: frappe-security-file-traversal
		with open(path, "rb") as f:
			frappe.local.response.filecontent = f.read()
		frappe.local.response.filename = space_pdf_filename(space_doc)
		frappe.local.response.content_type = "application/pdf"
		frappe.local.response.type = "download"
		return

	if frappe.cache().get_value(_failure_key(space_doc.name, fingerprint)):
		frappe.throw(_("Could not build the PDF for this space. Try again later."))

	if _claim_build(space_doc.name, fingerprint):
		frappe.enqueue("wiki.api.space_pdf.build_space_pdf", space=space_doc.name, queue="long")
	frappe.local.response.http_status_code = 202
	return {"status": "building"}


def space_pdf_filename(space_doc) -> str:
	return f"{(space_doc.route or '').rsplit('/', 1)[-1] or 'wiki'}.pdf"
