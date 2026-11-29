import frappe

TRANSLATION_VERSION_KEY = "wiki_translation_version"
CATALOG_PATH_SUFFIX = "/method/wiki.api.get_translations"
ONE_YEAR = 365 * 24 * 60 * 60


def get_translation_version() -> str:
	version = frappe.cache.get_value(TRANSLATION_VERSION_KEY)
	if not version:
		version = frappe.generate_hash(length=8)
		frappe.cache.set_value(TRANSLATION_VERSION_KEY, version)
	return version


def clear_translation_version(*args, **kwargs):
	frappe.cache.delete_value(TRANSLATION_VERSION_KEY)


def set_cache_headers(response, request):
	# Frappe v15 has no response_headers or http_cache, but runs after_request hooks everywhere.
	if (
		request.method == "GET"
		and request.path.endswith(CATALOG_PATH_SUFFIX)
		and request.args.get("v")
		and response.status_code == 200
	):
		response.headers["Cache-Control"] = f"private, max-age={ONE_YEAR}"
