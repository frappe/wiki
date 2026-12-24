import json
import os
import re
from functools import lru_cache
from inspect import signature

import frappe
from frappe.core.doctype.file.utils import get_content_hash

# Frappe v17 requires rate_limit=None on an unlimited guest method. Before v15.131.0 and v16.66.0 it is a TypeError.
NO_RATE_LIMIT = {"rate_limit": None} if "rate_limit" in signature(frappe.whitelist).parameters else {}

# Baked-in `lucide-hash` markup, used when the icon isn't in the generated table
# AND `lucide-hash` itself is somehow absent (missing/empty JSON at runtime). This
# is what guarantees a tab icon on the public reader can never render as an empty
# box — the last-resort fallback lives in code, not just the generated file.
_FALLBACK_INNER = (
	'<line x1="4" x2="20" y1="9" y2="9" /><line x1="4" x2="20" y1="15" y2="15" />'
	'<line x1="10" x2="8" y1="3" y2="21" /><line x1="16" x2="14" y1="3" y2="21" />'
)


def lucide_svg(icon: str | None, css_class: str = "size-4") -> str:
	"""Inline SVG markup for a `lucide-*` class name, for public templates.

	The SPA renders these icons through frappe-ui's Tailwind plugin, which the
	reader's separate Tailwind v4 build can't load — so a `lucide-*` class in a
	public template would render as an empty box. Inlining the SVG here keeps
	both surfaces on the same icon set without shipping the whole pack's CSS.

	The lookup table covers the curated picker list (see
	scripts/generate-public-lucide.mjs). Anything outside it falls back to
	`lucide-hash`, and if even that is missing to `_FALLBACK_INNER` — so this
	never returns empty markup for a set icon.
	"""
	table = _lucide_table()
	inner = table.get(icon or "") or table.get("lucide-hash") or _FALLBACK_INNER
	return (
		f'<svg class="{frappe.utils.escape_html(css_class)}" viewBox="0 0 24 24" fill="none" '
		'stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" '
		f'aria-hidden="true">{inner}</svg>'
	)


# The table is generated at build time and never changes at runtime, so a
# process-lifetime cache is enough.
@lru_cache(maxsize=1)
def _lucide_table() -> dict:
	try:
		# The filename is a fixed literal resolved under the wiki app root, never
		# user input, so this is not a traversal vector.
		# nosemgrep: frappe-security-file-traversal
		with open(frappe.get_app_path("wiki", "lucide_icons.json")) as f:
			return json.load(f)
	except (OSError, ValueError):
		return {}


def get_tailwindcss_hash():
	tailwindcss_path = frappe.get_app_path("wiki", "public/css/tailwind.css")
	content = open(tailwindcss_path).read()
	return get_content_hash(content)


def get_asset_hash(path: str) -> str:
	"""Content hash of a public asset, for cache-busting <script>/<link> tags.

	`path` is relative to the wiki app root, e.g. "public/js/pdf-viewer.js".
	Returns "" if the file can't be read so the tag still renders.
	"""
	# `path` is always a trusted literal from our own templates (never user input),
	# and is resolved under the wiki app root, so this is not a traversal vector.
	try:
		# nosemgrep: frappe-security-file-traversal
		with open(frappe.get_app_path("wiki", *path.split("/"))) as f:
			return get_content_hash(f.read())
	except OSError:
		return ""


@lru_cache
def fingerprint_js_url() -> str:
	# Frappe v16 bundles FingerprintJS; v15's own website_script.js loads it from the CDN.
	if os.path.exists(frappe.get_app_path("frappe", "public", "js", "lib", "fingerprintjs.js")):
		return "/assets/frappe/js/lib/fingerprintjs.js"
	return "https://openfpcdn.io/fingerprintjs/v3"


WIKI_APP_ROLES = frozenset(("Wiki User", "Wiki Manager", "System Manager"))


def check_app_permission():
	if frappe.get_cached_value("User", frappe.session.user, "user_type") == "Website User":
		return False
	return bool(WIKI_APP_ROLES.intersection(frappe.get_roles()))


def add_wiki_user_role(doc, event=None):
	if not any(r.role == "Wiki User" for r in doc.get("roles", [])):
		frappe.get_doc(
			{
				"doctype": "Has Role",
				"parent": doc.name,
				"parenttype": "User",
				"parentfield": "roles",
				"role": "Wiki User",
			}
		).insert(ignore_permissions=True)


# The palette a space's tint may resolve to, mirroring `SPACE_COLORS` in
# `frontend/src/lib/spaceIdentity.js`. Kept in sync by hand: the SPA reads it
# from frappe-ui's Avatar themes, and the reader's own Tailwind build ships the
# same six as `--surface-*-2` / `--ink-*-7`.
SPACE_COLORS = ("gray", "blue", "green", "amber", "red", "violet")

# The stand-in when no icon has been picked, same as the SPA's.
DEFAULT_SPACE_ICON = "lucide-book-open-text"

# An SVG is a script host, and `avatar` is a field a Wiki Manager can write. A
# stored mark is therefore only ever an <img> source -- which does not execute
# script -- and only after it proves to be an SVG data URI. See the same guard
# in `spaceIdentity.js`.
_AVATAR_DATA_URI = re.compile(r"\Adata:image/svg\+xml[;,]", re.IGNORECASE)


def space_avatar_src(avatar: str | None) -> str:
	value = (avatar or "").strip()
	return value if _AVATAR_DATA_URI.match(value) else ""


def space_color_theme(color: str | None, seed: str | None) -> str:
	"""The space's tint, hashed from its docname when none was picked.

	Frappe never rewrites a docname on a rename, so a space keeps its colour
	across one. The hash must stay identical to `spaceColorTheme`'s in
	`spaceIdentity.js` or the reader and the app would draw different colours
	for the same space.
	"""
	value = (color or "").strip()
	if value in SPACE_COLORS:
		return value

	digest = 0
	for char in seed or "":
		# & 0xFFFFFFFF then sign-correct: JS does this arithmetic on int32.
		digest = (digest * 31 + ord(char)) & 0xFFFFFFFF
		if digest >= 0x80000000:
			digest -= 0x100000000
	return SPACE_COLORS[abs(digest) % len(SPACE_COLORS)]


def space_mark(space) -> dict:
	"""A space's visual identity, resolved exactly as the SPA resolves it.

	`space` is anything with the five fields -- a `Wiki Space` document or a
	`frappe.get_all` row. Returns `mode` ("avatar", "icon", "logo" or
	"initial"), the `image` to draw for the first and third, the `icon` class
	for the second, the `color` behind it, and the `initial` letter.

	Ported from `resolveSpaceIdentity` in `frontend/src/lib/spaceIdentity.js`.
	The two must agree: a space that shows a green book in the app and a blue
	initial on its own reader page has two identities, not one.
	"""
	get = space.get if hasattr(space, "get") else lambda field: getattr(space, field, None)

	name = get("name") or ""
	label = get("space_name") or name
	color = space_color_theme(get("space_color"), name)
	mark = {"mode": "initial", "image": "", "icon": "", "color": color, "initial": label[:1].upper()}

	avatar = space_avatar_src(get("avatar"))
	if avatar:
		return {**mark, "mode": "avatar", "image": avatar}

	icon = (get("space_icon") or "").strip()
	if icon:
		# Anything outside the generated table would draw the fallback glyph
		# rather than an empty box; `lucide_svg` handles that itself.
		return {**mark, "mode": "icon", "icon": icon if icon.startswith("lucide-") else DEFAULT_SPACE_ICON}

	logo = get("app_switcher_logo")
	if logo:
		return {**mark, "mode": "logo", "image": logo}

	return mark


def see_latest_rows_after_lock_wait() -> None:
	"""Make a locking read return the latest committed row, as MariaDB did before 11.6.

	From 11.6, innodb_snapshot_isolation rejects a locking read of a row changed since the
	transaction's snapshot with error 1020, and the wiki's locks rely on that read.
	"""
	if frappe.db.db_type != "mariadb":
		return
	if frappe.db.sql("show variables like 'innodb_snapshot_isolation'"):
		frappe.db.sql("set session innodb_snapshot_isolation = off")


def user_cards(users: set[str]) -> dict[str, dict[str, str | None]]:
	"""Name and image for each user, falling back to the user ID for one that is gone."""
	if not users:
		return {}
	found = {
		user.name: user
		for user in frappe.get_all(
			"User",
			filters={"name": ("in", list(users))},
			fields=["name", "full_name", "user_image"],
		)
	}
	return {
		user: {
			"full_name": (found.get(user) or {}).get("full_name") or user,
			"image": (found.get(user) or {}).get("user_image"),
		}
		for user in users
	}
