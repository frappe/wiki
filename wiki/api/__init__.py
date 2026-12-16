import os

import frappe
from frappe.translate import get_all_languages, get_all_translations

CONVERTIBLE_IMAGE_EXTENSIONS = (".png", ".jpeg", ".jpg")


@frappe.whitelist()
def get_space_capabilities(space: str) -> dict:
	"""Return the current user's read/write capabilities for a Wiki Space.

	Used by the SPA to show/hide the Merge and contribute actions. Enforcement
	always remains server-side in the permission hooks and Change Request
	controller.
	"""
	from wiki.permissions import (
		can_contribute_to_space,
		can_delete_space,
		can_read_space,
		can_write_space,
	)

	return {
		"can_read": can_read_space(space),
		"can_write": can_write_space(space),
		"can_contribute": can_contribute_to_space(space),
		"can_delete": can_delete_space(space),
	}


@frappe.whitelist()
def get_user_info() -> dict:
	"""Get basic information about the logged-in user."""
	if frappe.session.user == "Guest":
		return {"is_logged_in": False}

	user = frappe.get_cached_doc("User", frappe.session.user)

	return {
		"name": user.name,
		"is_logged_in": True,
		"first_name": user.first_name,
		"last_name": user.last_name,
		"full_name": user.full_name,
		"email": user.email,
		"user_type": user.user_type,
		"user_image": user.user_image,
		"roles": [{"role": row.role} for row in user.roles],
		"brand_image": frappe.get_single_value("Website Settings", "banner_image"),
		"language": user.language,
	}


MAX_USER_CARDS = 100


@frappe.whitelist(methods=["POST"])
def get_user_cards(users: list[str]) -> dict:
	"""Name and image for each user ID, so the UI never shows a raw ID."""
	from wiki.frappe_wiki.doctype.wiki_change_request.wiki_change_request import user_cards

	if len(users) > MAX_USER_CARDS:
		frappe.throw(frappe._("Ask for at most {0} users at a time.").format(MAX_USER_CARDS))
	return user_cards(set(users))


@frappe.whitelist(allow_guest=True)  # nosemgrep: guest-whitelisted-method
def get_translations(lang: str | None = None):
	if lang not in get_all_languages():
		lang = frappe.local.lang
	return get_all_translations(lang)


def _to_webp(path_or_url: str) -> str:
	"""Swap any file extension for `.webp` (works for both fs paths and URLs)."""
	return os.path.splitext(path_or_url)[0] + ".webp"


def _save_webp_without_overwrite(image, name: str) -> str:
	"""Write `image` to a new file, never over an existing one.

	generate_file_name only checks that the name is free. Two same-named
	uploads converting at once (several images pasted together) both passed
	that check, and the second write replaced the first image.
	"""
	from frappe.core.doctype.file.utils import get_file_name
	from frappe.utils import get_files_path

	for _ in range(5):
		path = get_files_path(name)
		try:
			# nosemgrep: frappe-security-file-traversal
			f = open(path, "xb")
		except FileExistsError:
			name = get_file_name(name, frappe.generate_hash(length=6))
			continue
		try:
			with f:
				image.save(f, "WEBP")
		except Exception:
			os.remove(path)
			raise
		return name
	raise FileExistsError(name)


def convert_file_to_webp(file_doc) -> str:
	"""Convert a local PNG/JPEG File doc to WebP in place.

	Replaces the file on disk, deletes the original, and updates the doc's
	file_url. Returns the new (or unchanged, if not convertible) file_url.
	"""
	from frappe.core.doctype.file.file import get_local_image
	from frappe.core.doctype.file.utils import delete_file, generate_file_name
	from frappe.utils import get_files_path

	if not file_doc:
		return ""

	file_url = file_doc.file_url or ""
	# Only act on local site files of a convertible raster format.
	if not file_url.startswith("/files") or not file_url.lower().endswith(CONVERTIBLE_IMAGE_EXTENSIONS):
		return file_url

	webp_name = generate_file_name(_to_webp(file_doc.file_name or os.path.basename(file_url)))

	try:
		image, _, _ = get_local_image(file_url)
		webp_name = _save_webp_without_overwrite(image, webp_name)
	except Exception:
		# Corrupt or unsupported image — keep the original upload rather than
		# failing the whole request and losing the author's image.
		frappe.log_error(title="Wiki WebP conversion failed")
		return file_url

	# delete_file resolves public/private from the URL's leading segment, so it
	# must be given the /files/... url — not the absolute filesystem path.
	delete_file(file_url)

	file_doc.file_url = f"/files/{webp_name}"
	file_doc.file_name = webp_name
	file_doc.save()
	return file_doc.file_url


@frappe.whitelist()
def upload_wiki_asset():
	"""Upload handler for wiki editor assets.

	Wraps Frappe's standard file upload. When the `auto_convert_images_to_webp`
	Wiki Setting is enabled, uploaded PNG/JPEG images are converted to WebP
	before the File doc is returned, so the editor receives the optimized URL.
	"""
	from frappe import _
	from frappe.handler import upload_file
	from pypdf.errors import PyPdfError

	try:
		file_doc = upload_file()
	except PyPdfError:
		frappe.throw(_("This PDF could not be read. The file may be damaged."))

	if (
		file_doc
		and (file_doc.file_url or "").lower().endswith(CONVERTIBLE_IMAGE_EXTENSIONS)
		and frappe.get_cached_value("Wiki Settings", "Wiki Settings", "auto_convert_images_to_webp")
	):
		convert_file_to_webp(file_doc)
	return file_doc
