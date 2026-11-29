import frappe
from werkzeug.wrappers import Response

from wiki.api import get_translations
from wiki.tests import WikiTestCase
from wiki.translation import get_translation_version, set_cache_headers

CATALOG_PATH = "/api/method/wiki.api.get_translations"


class TestTranslationCache(WikiTestCase):
	def test_saving_a_translation_changes_the_version(self):
		before = get_translation_version()

		self.create_translation("fr", "Wiki cache check", "Verification du cache")

		self.assertNotEqual(get_translation_version(), before)

	def test_clearing_the_cache_changes_the_version(self):
		before = get_translation_version()

		frappe.clear_cache()

		self.assertNotEqual(get_translation_version(), before)

	def test_the_version_is_stable_between_requests(self):
		self.assertEqual(get_translation_version(), get_translation_version())

	def test_translations_follow_a_known_lang(self):
		self.create_translation("fr", "Wiki lang check", "Verification de la langue")

		self.assertEqual(get_translations(lang="fr").get("Wiki lang check"), "Verification de la langue")

	def test_an_unknown_lang_falls_back_to_the_request_language(self):
		self.create_translation("fr", "Wiki fallback check", "Verification du repli")
		previous = frappe.local.lang
		frappe.local.lang = "fr"
		self.addCleanup(setattr, frappe.local, "lang", previous)

		self.assertEqual(get_translations(lang="xx").get("Wiki fallback check"), "Verification du repli")

	def test_a_versioned_get_is_cached_for_a_year(self):
		response = self.respond("GET", CATALOG_PATH, {"v": "abc"})

		self.assertEqual(response.headers.get("Cache-Control"), "private, max-age=31536000")

	def test_other_requests_are_not_cached(self):
		cases = [
			("GET", CATALOG_PATH, {}, 200),
			("POST", CATALOG_PATH, {"v": "abc"}, 200),
			("GET", CATALOG_PATH, {"v": "abc"}, 500),
			("GET", "/api/method/wiki.api.get_user_info", {"v": "abc"}, 200),
		]
		for method, path, args, status in cases:
			with self.subTest(method=method, path=path, args=args, status=status):
				response = self.respond(method, path, args, status)
				self.assertIsNone(response.headers.get("Cache-Control"))

	def create_translation(self, language, source, translated):
		translation = frappe.get_doc(
			{
				"doctype": "Translation",
				"language": language,
				"source_text": source,
				"translated_text": translated,
			}
		).insert(ignore_permissions=True)
		self.addCleanup(translation.delete, ignore_permissions=True)

	def respond(self, method, path, args, status=200):
		response = Response(status=status)
		set_cache_headers(response, frappe._dict(method=method, path=path, args=args))
		return response
