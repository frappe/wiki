import json
from collections import defaultdict
from unittest.mock import patch

import frappe

from wiki.tests import WikiTestCase as FrappeTestCase
from wiki.tests.factory import make_user
from wiki.utils import (
	DEFAULT_SPACE_ICON,
	SPACE_COLORS,
	fingerprint_js_url,
	lucide_svg,
	space_color_theme,
	space_mark,
)


class TestLucideSvg(FrappeTestCase):
	"""The public reader inlines tab icons server-side; these guard the promise
	that a tab icon can never render as an empty box."""

	def test_known_icon_inlines_its_markup(self):
		svg = lucide_svg("lucide-house")
		self.assertIn("<svg", svg)
		self.assertIn("<path", svg)

	def test_unknown_icon_falls_back_to_non_empty_svg(self):
		svg = lucide_svg("lucide-not-a-real-icon")
		self.assertIn("<svg", svg)
		# lucide-hash fallback — never an empty string.
		self.assertTrue(svg.strip())

	def test_none_icon_still_returns_non_empty_svg(self):
		self.assertIn("<svg", lucide_svg(None))

	def test_survives_a_missing_lookup_table(self):
		# Even with no generated table at all, the baked-in fallback renders.
		from wiki import utils

		utils._lucide_table.cache_clear()
		original = frappe.get_app_path
		frappe.get_app_path = lambda *a, **k: "/nonexistent/lucide_icons.json"
		try:
			svg = lucide_svg("lucide-house")
		finally:
			frappe.get_app_path = original
			utils._lucide_table.cache_clear()
		self.assertIn("<svg", svg)
		self.assertIn("<line", svg)


class TestSpaceMark(FrappeTestCase):
	"""The reader resolves a space's identity with its own copy of the rules in
	`frontend/src/lib/spaceIdentity.js`. These guard the two things a copy can
	get wrong: the priority order, and the colour a space with no colour gets.
	"""

	SVG = "data:image/svg+xml;utf8,<svg/>"

	def _space(self, **fields):
		return {
			"name": "SPACE-1",
			"space_name": "Engineering",
			"avatar": "",
			"space_icon": "",
			"space_color": "",
			"app_switcher_logo": "",
			**fields,
		}

	def test_a_generated_mark_wins_over_an_icon_and_a_logo(self):
		mark = space_mark(
			self._space(avatar=self.SVG, space_icon="lucide-rocket", app_switcher_logo="/files/a.png")
		)
		self.assertEqual(mark["mode"], "avatar")
		self.assertEqual(mark["image"], self.SVG)

	def test_an_icon_wins_over_a_logo(self):
		mark = space_mark(self._space(space_icon="lucide-rocket", app_switcher_logo="/files/a.png"))
		self.assertEqual(mark["mode"], "icon")
		self.assertEqual(mark["icon"], "lucide-rocket")

	def test_a_logo_is_the_last_image(self):
		mark = space_mark(self._space(app_switcher_logo="/files/a.png"))
		self.assertEqual(mark["mode"], "logo")
		self.assertEqual(mark["image"], "/files/a.png")

	def test_a_space_with_no_mark_falls_back_to_its_initial(self):
		mark = space_mark(self._space())
		self.assertEqual(mark["mode"], "initial")
		self.assertEqual(mark["initial"], "E")

	def test_an_unusable_avatar_falls_through_rather_than_drawing_nothing(self):
		for value in ('<svg onload="alert(1)"/>', "data:text/html,<script>", "javascript:alert(1)"):
			with self.subTest(value=value):
				self.assertEqual(space_mark(self._space(avatar=value))["mode"], "initial")

	def test_an_icon_outside_the_curated_set_still_draws_something(self):
		mark = space_mark(self._space(space_icon="rocket"))
		self.assertEqual(mark["icon"], DEFAULT_SPACE_ICON)

	def test_an_off_palette_colour_resolves_to_one_that_exists(self):
		self.assertIn(space_mark(self._space(space_color="fuchsia"))["color"], SPACE_COLORS)

	def test_a_derived_colour_matches_the_app(self):
		"""The two hashes must agree, or a space is one colour in the app and
		another on its own page. These expectations are what
		`spaceColorTheme('', name)` returns in the browser."""
		for name, expected in (("SPACE-1", "red"), ("05hi0prpqb", "violet"), ("", "gray")):
			with self.subTest(name=name):
				self.assertEqual(space_color_theme("", name), expected)


class TestFingerprintJsUrl(FrappeTestCase):
	def setUp(self):
		fingerprint_js_url.cache_clear()
		self.addCleanup(fingerprint_js_url.cache_clear)

	def test_uses_the_copy_frappe_bundles(self):
		with patch("wiki.utils.os.path.exists", return_value=True):
			self.assertEqual(fingerprint_js_url(), "/assets/frappe/js/lib/fingerprintjs.js")

	def test_falls_back_to_the_cdn_when_frappe_bundles_none(self):
		with patch("wiki.utils.os.path.exists", return_value=False):
			self.assertEqual(fingerprint_js_url(), "https://openfpcdn.io/fingerprintjs/v3")


class TestWikiAppOnDesk(FrappeTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request_cache = defaultdict(dict)

	def wiki_on_apps_screen(self, user: str) -> bool:
		from frappe.apps import get_apps

		frappe.set_user(user)
		frappe.local.request_cache = defaultdict(dict)
		return any(app["name"] == "wiki" for app in get_apps())

	def make_wiki_user(self) -> str:
		user = make_user("desk-wiki-user@example.com", "Wiki User").name
		self.assertNotIn("Wiki Manager", frappe.get_roles(user))
		return user

	def make_desk_user_without_wiki_user(self, role: str = "Report Manager") -> str:
		user = make_user(f"desk-{frappe.scrub(role)}@example.com", role)
		user.reload()
		user.remove_roles("Wiki User")
		self.assertEqual(user.user_type, "System User")
		self.assertNotIn("Wiki User", frappe.get_roles(user.name))
		return user.name

	def test_wiki_user_sees_the_wiki_app(self):
		self.assertTrue(self.wiki_on_apps_screen(self.make_wiki_user()))

	def test_desk_user_the_wiki_app_would_turn_away_does_not_see_it(self):
		users = {
			role: self.make_desk_user_without_wiki_user(role) for role in ("Report Manager", "Wiki Approver")
		}
		for role, user in users.items():
			with self.subTest(role=role):
				self.assertFalse(self.wiki_on_apps_screen(user))

	def test_portal_user_is_not_sent_to_the_wiki_app(self):
		user = make_user("portal-wiki-user@example.com").name
		self.assertEqual(frappe.db.get_value("User", user, "user_type"), "Website User")
		self.assertIn("Wiki User", frappe.get_roles(user))

		self.assertFalse(self.wiki_on_apps_screen(user))

	def test_wiki_desktop_icon_follows_the_app_permission(self):
		try:
			from frappe.desk.doctype.desktop_icon.desktop_icon import is_icon_permitted
		except ImportError:
			self.skipTest("this Frappe has no Desktop Icon grid")

		with open(frappe.get_app_path("wiki", "desktop_icon", "wiki.json")) as f:
			icon = frappe.get_doc(json.load(f))
		roles = [row.role for row in icon.roles]

		for user, expected in [
			(self.make_wiki_user(), True),
			(self.make_desk_user_without_wiki_user(), False),
		]:
			frappe.set_user(user)
			self.assertEqual(is_icon_permitted(icon, frappe._dict(), roles=roles, icon_module=None), expected)
