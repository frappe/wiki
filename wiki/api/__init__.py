import os
from functools import partial
from io import BytesIO

import frappe
from frappe.translate import get_all_languages, get_all_translations

from wiki.utils import NO_RATE_LIMIT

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


@frappe.whitelist(allow_guest=True, methods=["GET"], **NO_RATE_LIMIT)  # nosemgrep: guest-whitelisted-method
def get_translations(lang: str | None = None):
	if lang not in get_all_languages():
		lang = frappe.local.lang
	return get_all_translations(lang)


def convert_file_to_webp(file_doc) -> str:
	"""Convert a local PNG/JPEG File doc to WebP in place.

	Returns the new file_url, or the unchanged one if the file is not convertible. When a step
	fails, the original row and file stay as they were and the failure is logged.
	"""
	from rq.timeouts import JobTimeoutException

	if not file_doc:
		return ""

	file_url = file_doc.file_url or ""
	# Only act on local site files of a convertible raster format.
	if not file_url.startswith("/files") or not file_url.lower().endswith(CONVERTIBLE_IMAGE_EXTENSIONS):
		return file_url

	message_count = len(frappe.local.message_log)
	webp_file = frappe.new_doc("File")
	frappe.db.savepoint("webp_conversion")
	try:
		_replace_with_webp(file_doc, webp_file)
	except frappe.QueryDeadlockError:
		# The database already rolled back the whole transaction, savepoint included.
		raise
	except Exception as error:
		frappe.db.rollback(save_point="webp_conversion")
		if not webp_file.get("blob"):
			_delete_file_without_row(webp_file.file_url)
		file_doc.reload()
		if isinstance(error, frappe.QueryTimeoutError | JobTimeoutException):
			raise

		del frappe.local.message_log[message_count:]
		frappe.log_error(title="Wiki WebP conversion failed")
	else:
		frappe.db.release_savepoint("webp_conversion")
	return file_doc.file_url


def _replace_with_webp(file_doc, webp_file) -> None:
	"""Move `file_doc` to a WebP copy of its image, which `webp_file` stores through the File API."""
	original_url = file_doc.file_url
	delete_original = partial(_delete_file_without_row, original_url)
	# Frappe's garbage collection owns the bytes of a blob.
	original_has_blob = bool(file_doc.get("blob"))
	if not original_has_blob:
		frappe.db.after_rollback.add(delete_original)

	stem = os.path.splitext(file_doc.file_name or os.path.basename(original_url))[0]
	webp_file.update(
		{
			# File overwrites a same-named file written at the same moment, so the name must be unique.
			"file_name": f"{stem[:60]}-{frappe.generate_hash(length=10)}.webp",
			"is_private": file_doc.is_private,
			"content": _get_webp_content(file_doc),
		}
	)
	webp_file.flags.ignore_permissions = file_doc.flags.ignore_permissions
	webp_file.insert()

	file_doc.file_name = f"{stem}.webp"
	for fieldname in ("file_url", "file_type", "file_size", "content_hash", "blob"):
		if file_doc.meta.has_field(fieldname):
			file_doc.set(fieldname, webp_file.get(fieldname))
	file_doc.save()
	frappe.delete_doc("File", webp_file.name, ignore_permissions=True, delete_permanently=True)

	if not original_has_blob:
		frappe.db.after_commit.add(delete_original)


def _get_webp_content(file_doc) -> bytes:
	from PIL import Image

	buffer = BytesIO()
	with Image.open(BytesIO(file_doc.get_content())) as image:
		image.save(buffer, "WEBP")
	return buffer.getvalue()


def _delete_file_without_row(file_url: str | None) -> None:
	from frappe.core.doctype.file.utils import delete_file

	if file_url and file_url.startswith("/files/") and not frappe.db.exists("File", {"file_url": file_url}):
		delete_file(file_url)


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
