# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""One-way GitHub → Wiki sync engine.

Pulls a repo's docs folder, infers a page tree, and drives the *existing* merge
applier (`_apply_merge_changes_only`) with a target revision synthesized outside
a Change Request. The repo is the single source of truth; the wiki is read-only.

The GitHub HTTP helpers (`_fetch_*`) are module-level so tests can monkeypatch
them — the engine itself is transport-agnostic and takes an optional token so
real auth (TB4) can be slotted in without touching the merge logic.
"""

from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

import frappe
import requests
import yaml
from filelock import FileLock, Timeout
from frappe import _
from frappe.utils import get_site_path, now_datetime
from frappe.utils.synchronization import LOCKS_DIR
from frappe.website.utils import cleanup_page_name

from wiki.api.wiki_space import lock_wiki_space
from wiki.frappe_wiki.doctype.wiki_change_request.wiki_change_request import (
	_apply_merge_changes_only,
	_classify_changes,
)
from wiki.frappe_wiki.doctype.wiki_revision.wiki_revision import (
	changed_doc_keys,
	create_revision,
	create_revision_from_live_tree,
	get_or_create_content_blobs,
	get_revision_item_map,
)
from wiki.telemetry import capture, error_kind
from wiki.utils import see_latest_rows_after_lock_wait
from wiki.wiki.doctype.wiki_space.wiki_space import space_name_from_route

GITHUB_API = "https://api.github.com"
MARKDOWN_EXTENSIONS = (".md", ".mdx")
LANDING_BASENAMES = ("readme.md", "index.md", "readme.mdx", "index.mdx")
WIKI_CONFIG_FILENAMES = (".wiki.yml", ".wiki.yaml", ".wiki.json")
# Prefix of a file-less sidebar group's source_path. Fixed, not the config file's
# name, so switching the config format does not recreate every group.
SIDEBAR_GROUP_SOURCE_PREFIX = ".wiki.json"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".avif")

H1_PATTERN = re.compile(r"^#\s+(.+?)\s*#*\s*$")
# Leading YAML front matter: "---" on the very first line (optional BOM), the
# YAML body, then a closing "---" or "..." line. Non-greedy so it stops at the
# first closing delimiter; a "---" thematic break later in the body is untouched.
FRONT_MATTER_PATTERN = re.compile(r"^﻿?---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*\r?\n?", re.DOTALL)
# Markdown image: ![alt](src "optional title"). Groups: 1=prefix "![alt](",
# 2=src (optionally <>-wrapped), 3=optional title, 4=closing ")".
MD_IMAGE_PATTERN = re.compile(r"(!\[[^\]]*\]\(\s*)(<[^>]+>|[^)\s]+)(\s+[^)]*)?(\))")
# HTML image tags, such as the <source>/<img> pair in a light/dark <picture>, and the
# src/srcset attributes inside one. Groups: 1=prefix up to the quote, 2=quote, 3=value.
HTML_IMAGE_TAG_PATTERN = re.compile(r"<(?:img|source)\b[^>]*>", re.IGNORECASE)
HTML_IMAGE_ATTR_PATTERN = re.compile(r"""(\s(?:src|srcset)\s*=\s*)(["'])(.*?)\2""", re.IGNORECASE | re.DOTALL)
# Markdown link: [text](url "title"). Same groups as the image pattern, but the
# negative lookbehind on "!" excludes images (already handled separately).
MD_LINK_PATTERN = re.compile(r"(?<!!)(\[[^\]]*\]\(\s*)(<[^>]+>|[^)\s]+)(\s+[^)]*)?(\))")


def build_github_edit_url(repo_full_name: str | None, branch: str | None, source_path: str | None) -> str:
	"""URL that opens a synced page's source file in GitHub's web editor.

	Empty string when the inputs can't form one — notably folder-only groups,
	whose source_path is a directory with nothing to open in the editor.
	(Python twin of frontend/src/lib/github.js buildGithubEditUrl.)
	"""
	if not (repo_full_name and branch and source_path):
		return ""
	if not source_path.lower().endswith(MARKDOWN_EXTENSIONS):
		return ""
	return f"https://github.com/{repo_full_name}/edit/{branch}/{source_path.lstrip('/')}"


# --------------------------------------------------------------------------- #
# GitHub HTTP (monkeypatched in tests)
# --------------------------------------------------------------------------- #
def _github_headers(token: str | None) -> dict[str, str]:
	headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
	if token:
		headers["Authorization"] = f"Bearer {token}"
	return headers


class LocalFolder:
	"""A docs folder on disk, read the way the sync reads a GitHub tree, to preview docs before a push.

	Blob SHAs are git's blob hashes, so an unchanged image keeps its SHA and reuses its imported File.
	Paths start with ``docs_subdir``, as they do in the repository, so a space that also syncs from
	GitHub matches the same pages.
	"""

	def __init__(self, path: str | Path, docs_subdir: str | None = None):
		self.path = Path(path).resolve()
		self.docs_subdir = PurePosixPath((docs_subdir or "").strip("/"))
		if not self.path.is_dir():
			frappe.throw(_("{0} is not a folder.").format(self.path))
		self.paths_by_sha: dict[str, Path] = {}

	def files(self) -> list[Path]:
		"""Every file, skipping hidden folders such as .git (hidden files such as .wiki.yml stay)."""
		return sorted(
			file
			for file in self.path.rglob("*")
			if file.is_file()
			and not any(part.startswith(".") for part in file.relative_to(self.path).parts[:-1])
		)

	def get_stamp(self) -> tuple:
		"""Path, size and modification time of every file: cheap to compare between polls."""
		return tuple((str(file), file.stat().st_size, file.stat().st_mtime_ns) for file in self.files())

	def get_tree(self) -> list[dict[str, Any]]:
		entries, folders = [], set()
		self.paths_by_sha = {}
		for file in self.files():
			relative = self.docs_subdir / file.relative_to(self.path).as_posix()
			for parent in reversed(relative.parents[:-1]):
				if parent not in folders:
					folders.add(parent)
					entries.append({"path": parent.as_posix(), "type": "tree", "sha": ""})
			content = file.read_bytes()
			sha = hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()
			self.paths_by_sha[sha] = file
			entries.append({"path": relative.as_posix(), "type": "blob", "sha": sha})
		return entries

	@property
	def head_sha(self) -> str:
		"""One hash of every path and blob SHA, standing in for the commit SHA."""
		listing = "\n".join(f"{entry['path']} {entry['sha']}" for entry in self.get_tree())
		return hashlib.sha1(listing.encode()).hexdigest()

	def get_blob_bytes(self, sha: str) -> bytes:
		return self.paths_by_sha[sha].read_bytes()


def _fetch_head_sha(repo: str | LocalFolder, branch: str, token: str | None = None) -> str:
	if isinstance(repo, LocalFolder):
		return repo.head_sha
	resp = requests.get(
		f"{GITHUB_API}/repos/{repo}/git/ref/heads/{branch}",
		headers=_github_headers(token),
		timeout=30,
	)
	resp.raise_for_status()
	return resp.json()["object"]["sha"]


def _fetch_tree(repo: str | LocalFolder, ref: str, token: str | None = None) -> list[dict[str, Any]]:
	if isinstance(repo, LocalFolder):
		return repo.get_tree()
	resp = requests.get(
		f"{GITHUB_API}/repos/{repo}/git/trees/{ref}?recursive=1",
		headers=_github_headers(token),
		timeout=30,
	)
	resp.raise_for_status()
	data = resp.json()
	if data.get("truncated"):
		frappe.throw(
			_(
				"Repository tree for {0} is too large (>100,000 entries) and was truncated by GitHub."
				" Narrow the sync to a sub-directory via the 'Docs Subdirectory' field."
			).format(repo)
		)
	return data.get("tree", [])


def _fetch_blob(repo: str | LocalFolder, sha: str, token: str | None = None) -> str:
	if isinstance(repo, LocalFolder):
		return repo.get_blob_bytes(sha).decode("utf-8")
	resp = requests.get(
		f"{GITHUB_API}/repos/{repo}/git/blobs/{sha}",
		headers=_github_headers(token),
		timeout=30,
	)
	resp.raise_for_status()
	data = resp.json()
	if data.get("encoding") == "base64":
		return base64.b64decode(data.get("content") or "").decode("utf-8")
	return data.get("content") or ""


def _fetch_blob_bytes(repo: str | LocalFolder, sha: str, token: str | None = None) -> bytes:
	"""Fetch a raw (binary) blob — for images, which must not be utf-8 decoded."""
	if isinstance(repo, LocalFolder):
		return repo.get_blob_bytes(sha)
	resp = requests.get(
		f"{GITHUB_API}/repos/{repo}/git/blobs/{sha}",
		headers=_github_headers(token),
		timeout=30,
	)
	resp.raise_for_status()
	data = resp.json()
	if data.get("encoding") == "base64":
		return base64.b64decode(data.get("content") or "")
	return (data.get("content") or "").encode("utf-8")


# --------------------------------------------------------------------------- #
# Repo image import (→ Frappe File, optional WebP, rewritten links)
# --------------------------------------------------------------------------- #
def _is_repo_relative(src: str) -> bool:
	"""True only for a repo-relative path (image src or page link) we should rewrite.

	External URLs (``http(s)://``, protocol-relative), ``data:`` URIs, in-page
	anchors, and already-stored ``/files/`` URLs are left untouched.
	"""
	if not src:
		return False
	low = src.lower()
	if low.startswith(("http://", "https://", "//", "data:", "mailto:", "/files/", "/private/files/", "#")):
		return False
	return "://" not in src


def _import_repo_image(
	space: frappe.Document, repo_path: str, sha: str, repo: str, token: str | None = None
) -> str | None:
	"""Import one repo image as a Frappe File, returning its ``/files/…`` URL.

	Idempotent per (space, blob SHA): the File is named ``gitimg-<sha>.<ext>`` and
	attached to the Wiki Space, so an unchanged image SHA reuses the existing File
	(no re-upload, no content churn). WebP conversion runs when the setting is on.
	"""
	ext = ("." + repo_path.rsplit(".", 1)[1].lower()) if "." in repo_path else ""
	stem = f"gitimg-{sha}"
	existing = frappe.get_all(
		"File",
		filters={
			"attached_to_doctype": "Wiki Space",
			"attached_to_name": space.name,
			"file_name": ["like", f"{stem}.%"],
		},
		fields=["file_url"],
		limit=1,
	)
	if existing:
		return existing[0].file_url

	image_bytes = _fetch_blob_bytes(repo, sha, token)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{stem}{ext}",
			"attached_to_doctype": "Wiki Space",
			"attached_to_name": space.name,
			"is_private": 0,
			"content": image_bytes,
		}
	).insert(ignore_permissions=True)

	from wiki.api import CONVERTIBLE_IMAGE_EXTENSIONS, convert_file_to_webp

	if ext in CONVERTIBLE_IMAGE_EXTENSIONS and frappe.get_cached_value(
		"Wiki Settings", "Wiki Settings", "auto_convert_images_to_webp"
	):
		return convert_file_to_webp(file_doc) or file_doc.file_url
	return file_doc.file_url


def _delete_unused_images(space: frappe.Document) -> None:
	"""Delete the space's imported repo images that no page in the space links to any more."""
	root_lft, root_rgt = frappe.db.get_value("Wiki Document", space.root_group, ["lft", "rgt"])
	contents = frappe.get_all(
		"Wiki Document",
		filters=[["lft", ">=", root_lft], ["rgt", "<=", root_rgt]],
		pluck="content",
		limit=0,
	)
	used = "\n".join(content or "" for content in contents)
	images = frappe.get_all(
		"File",
		filters={
			"attached_to_doctype": "Wiki Space",
			"attached_to_name": space.name,
			"file_name": ["like", "gitimg-%"],
		},
		fields=["name", "file_url"],
		limit=0,
	)
	for image in images:
		if image.file_url not in used:
			frappe.delete_doc("File", image.name, ignore_permissions=True)


def _rewrite_image_links(
	content: str,
	source_path: str,
	repo: str,
	sha_by_path: dict[str, str],
	space: frappe.Document | None,
	token: str | None = None,
) -> str:
	"""Rewrite repo-relative image links to imported ``/files/…`` URLs.

	Covers Markdown ``![alt](src)`` and the ``src``/``srcset`` of HTML ``<img>`` and
	``<source>`` tags, which is how a ``<picture>`` gives an image a dark version.
	Each path that resolves (relative to the source file's directory) to an image
	blob in the repo tree is imported and rewritten in place — *before* the content
	is hashed into a blob, so the deduped blob already carries final, stable URLs.
	``space=None`` (pure inference, no sync target) is a no-op.
	"""
	if not content or not space or not source_path:
		return content

	base_dir = posixpath.dirname(source_path)

	def imported_url(src: str) -> str | None:
		if not _is_repo_relative(src):
			return None
		resolved = posixpath.normpath(posixpath.join(base_dir, src))
		# A "../" that climbs above the repo root can't be in the tree.
		if resolved.startswith("..") or not resolved.lower().endswith(IMAGE_EXTENSIONS):
			return None
		blob_sha = sha_by_path.get(resolved)
		if not blob_sha:
			return None
		return _import_repo_image(space, resolved, blob_sha, repo, token)

	def markdown_image(match: re.Match) -> str:
		url = imported_url(match.group(2).strip("<>").strip())
		if not url:
			return match.group(0)
		return f"{match.group(1)}{url}{match.group(3) or ''}{match.group(4)}"

	def html_attribute(match: re.Match) -> str:
		# A srcset holds comma-separated candidates, each a URL and an optional descriptor.
		candidates, changed = [], False
		for candidate in match.group(3).split(","):
			src, _, descriptor = candidate.strip().partition(" ")
			url = imported_url(src)
			changed = changed or bool(url)
			candidates.append(f"{url} {descriptor}".strip() if url else candidate.strip())
		if not changed:
			return match.group(0)
		return f"{match.group(1)}{match.group(2)}{', '.join(candidates)}{match.group(2)}"

	def html_tag(match: re.Match) -> str:
		return HTML_IMAGE_ATTR_PATTERN.sub(html_attribute, match.group(0))

	content = MD_IMAGE_PATTERN.sub(markdown_image, content)
	return HTML_IMAGE_TAG_PATTERN.sub(html_tag, content)


def get_link_targets(src_to_route: dict[str, str]) -> dict[str, str]:
	"""Map every path a page link may use to its route: the file, its extension-less
	stem, and (for ``index``/``README``) its folder. A file wins over a same-named folder."""
	markdown_paths = [path for path in src_to_route if path.lower().endswith(MARKDOWN_EXTENSIONS)]
	# Later writes win: folder groups, then folder landings, then files.
	targets = {
		path: route for path, route in src_to_route.items() if not path.lower().endswith(MARKDOWN_EXTENSIONS)
	}
	for path in markdown_paths:
		if posixpath.basename(path).lower() in LANDING_BASENAMES:
			targets[posixpath.dirname(path)] = src_to_route[path]
	for path in markdown_paths:
		targets[posixpath.splitext(path)[0]] = src_to_route[path]
		targets[path] = src_to_route[path]
	return targets


def _rewrite_internal_links(
	content: str, source_path: str, link_targets: dict[str, str], docs_root: str = ""
) -> str:
	"""Rewrite repo-relative Markdown page links to their live wiki routes.

	``[text](getting-started/install.md)`` on ``docs/index.md`` becomes
	``[text](/my-space/getting-started/install)``. A relative link resolves from the
	source file's folder; a ``/``-rooted link resolves from ``docs_root``, as docs
	sites do. Paths are looked up in ``link_targets`` (see ``get_link_targets``), so
	extension-less, ``.html`` and folder links resolve too. A trailing ``#fragment``
	is preserved. External links, in-page anchors, and links to non-synced files are
	left untouched.
	"""
	if not content or not source_path:
		return content

	base_dir = posixpath.dirname(source_path)

	def repl(match: re.Match) -> str:
		raw = match.group(2)
		url = raw.strip("<>").strip()
		if not _is_repo_relative(url):
			return match.group(0)
		path_part, _, fragment = url.partition("#")
		if not path_part:
			return match.group(0)
		if path_part.startswith("/"):
			resolved = posixpath.normpath(posixpath.join(docs_root, path_part.lstrip("/")))
		else:
			resolved = posixpath.normpath(posixpath.join(base_dir, path_part))
		resolved = "" if resolved == "." else resolved.removesuffix(".html")
		route = link_targets.get(resolved)
		if not route:
			return match.group(0)
		new_url = f"/{route}" + (f"#{fragment}" if fragment else "")
		return f"{match.group(1)}{new_url}{match.group(3) or ''}{match.group(4)}"

	return MD_LINK_PATTERN.sub(repl, content)


# --------------------------------------------------------------------------- #
# Structure inference
# --------------------------------------------------------------------------- #
def _extract_title(content: str) -> str | None:
	for line in (content or "").splitlines():
		match = H1_PATTERN.match(line.strip())
		if match:
			return match.group(1).strip()
	return None


def strip_title_heading(content: str, title: str) -> str:
	"""Drop a leading H1 that repeats the page title, which the reader already shows.

	A heading-only page keeps its H1, since an empty page gets placeholder content.
	"""
	first_line, _, rest = (content or "").lstrip().partition("\n")
	match = H1_PATTERN.match(first_line.strip())
	if not match or match.group(1).strip() != (title or "").strip() or not rest.strip():
		return content
	return rest.lstrip("\r\n")


def _humanize(name: str) -> str:
	return name.replace("-", " ").replace("_", " ").strip().title()


def strip_front_matter(raw: str) -> tuple[str, dict[str, Any]]:
	"""Split a leading YAML front matter block off the Markdown body.

	Returns ``(body, meta)``. Docs repos (Docusaurus/Hugo/Jekyll/mkdocs) prefix
	files with a ``---``-delimited YAML block that otherwise renders as a stray
	setext heading. Malformed front matter (unparseable YAML or a non-mapping
	result — e.g. a leading ``---`` that's really a thematic break) is left
	**intact**: ``(raw, {})`` — surface the odd file rather than eat content.
	"""
	if not raw:
		return raw, {}
	match = FRONT_MATTER_PATTERN.match(raw)
	if not match:
		return raw, {}
	try:
		meta = yaml.safe_load(match.group(1))
	except yaml.YAMLError:
		return raw, {}
	if not isinstance(meta, dict):
		return raw, {}
	return raw[match.end() :], meta


def _front_matter_title(meta: dict[str, Any]) -> str | None:
	"""The front matter ``title`` when it's a usable scalar, else ``None``."""
	title = meta.get("title")
	# bool is an int subclass; a YAML `true` title is meaningless here.
	if isinstance(title, str | int | float) and not isinstance(title, bool):
		return str(title).strip() or None
	return None


_FALSY_FRONT_MATTER = {"false", "no", "0", "off", "n"}


def _coerce_bool(value: Any) -> bool | None:
	"""Best-effort YAML scalar → bool, or ``None`` when it isn't a usable scalar."""
	if isinstance(value, bool):
		return value
	if isinstance(value, int | float):
		return bool(value)
	if isinstance(value, str):
		return value.strip().lower() not in _FALSY_FRONT_MATTER
	return None


def _front_matter_published(meta: dict[str, Any]) -> bool | None:
	"""Publish state from front matter, or ``None`` when unspecified.

	``is_published``/``published`` map straight through; ``draft`` is the inverse
	(a draft page is unpublished). An absent (or unparseable) key returns ``None``
	so the node keeps the default — published.
	"""
	for key in ("is_published", "published"):
		if key in meta:
			coerced = _coerce_bool(meta[key])
			if coerced is not None:
				return coerced
	if "draft" in meta:
		coerced = _coerce_bool(meta["draft"])
		if coerced is not None:
			return not coerced
	return None


def _published_flag(meta: dict[str, Any]) -> int:
	"""1/0 for a node's ``is_published``; defaults to published when unspecified."""
	published = _front_matter_published(meta)
	return 1 if published is None or published else 0


def _front_matter_slug(meta: dict[str, Any]) -> str | None:
	"""The front matter ``slug`` when it's a usable scalar, else ``None``."""
	slug = meta.get("slug")
	if isinstance(slug, str | int | float) and not isinstance(slug, bool):
		return str(slug).strip() or None
	return None


# Common ordering keys across Docusaurus (`sidebar_position`), Jekyll (`nav_order`)
# and Hugo (`weight`). All share the same direction: a lower number sorts earlier.
_ORDER_KEYS = ("sidebar_position", "nav_order", "weight", "order")


def _front_matter_order(meta: dict[str, Any]) -> float | None:
	"""Numeric sibling-order from front matter, or ``None`` when unspecified."""
	for key in _ORDER_KEYS:
		if key not in meta:
			continue
		value = meta[key]
		if isinstance(value, bool):
			continue
		if isinstance(value, int | float):
			return float(value)
		if isinstance(value, str):
			try:
				return float(value.strip())
			except ValueError:
				continue
	return None


def build_nodes(
	repo: str,
	tree_entries: list[dict[str, Any]],
	docs_subdir: str | None,
	token: str | None = None,
	space: frappe.Document | None = None,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
	"""Infer a page tree from a flat GitHub tree listing.

	Returns ``(nodes, root_content, root_landing_path)`` where each node is a
	dict describing a group (folder) or leaf (``.md``) page. ``README.md`` /
	``index.md`` become the *landing* content of their folder rather than a
	standalone page; the repo-root landing maps onto the space's root group.
	"""
	prefix = (docs_subdir or "").strip("/")

	md_files = []
	for entry in tree_entries:
		if entry.get("type") != "blob":
			continue
		path = entry.get("path") or ""
		if prefix:
			if not path.startswith(prefix + "/"):
				continue
			rel = path[len(prefix) + 1 :]
		else:
			rel = path
		if not rel.lower().endswith(MARKDOWN_EXTENSIONS):
			continue
		# Skip dot-directories/files (.github, .vscode, …) — repo plumbing such as
		# issue/PR templates and workflows is never wiki content.
		if any(seg.startswith(".") for seg in rel.split("/")):
			continue
		md_files.append({"path": path, "rel": rel, "sha": entry.get("sha")})

	dirs: set[str] = set()
	landings: dict[str, dict[str, Any]] = {}
	pages: list[dict[str, Any]] = []
	for f in md_files:
		parts = f["rel"].split("/")
		for i in range(1, len(parts)):
			dirs.add("/".join(parts[:i]))
		dir_rel = "/".join(parts[:-1])
		if parts[-1].lower() in LANDING_BASENAMES:
			landings[dir_rel] = f
		else:
			f["dir_rel"] = dir_rel
			pages.append(f)

	sha_by_path = {e.get("path"): e.get("sha") for e in tree_entries if e.get("type") == "blob"}

	def full(rel: str) -> str:
		return f"{prefix}/{rel}" if prefix else rel

	def content_of(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
		"""Return ``(body, front_matter_meta)`` — body stripped of front matter and image-rewritten."""
		body, meta = strip_front_matter(_fetch_blob(repo, f["sha"], token))
		body = _rewrite_image_links(body, f["path"], repo, sha_by_path, space, token)
		return body, meta

	nodes: list[dict[str, Any]] = []

	for folder in sorted(dirs):
		landing = landings.get(folder)
		content, meta = content_of(landing) if landing else ("", {})
		seg = folder.split("/")[-1]
		nodes.append(
			{
				"is_group": 1,
				"dir": folder,
				"parent_dir": "/".join(folder.split("/")[:-1]),
				# A group's source_path is its landing file (README.md/index.md) when
				# one exists, so "Edit on GitHub" (TB2) opens the actual editable file;
				# folders with no landing keep the directory path (nothing to edit).
				"source_path": landing["path"] if landing else full(folder),
				"landing_path": landing["path"] if landing else None,
				# Title precedence: front-matter title → first H1 → humanized name.
				"title": _front_matter_title(meta) or _extract_title(content) or _humanize(seg),
				# Slug from front-matter override, else the (unique) path segment —
				# not the title, since two pages sharing an H1 would collide on route.
				"slug": _front_matter_slug(meta) or seg,
				"content": content,
				"is_published": _published_flag(meta),
				"order": _front_matter_order(meta),
				"seg": seg,
			}
		)

	for f in pages:
		content, meta = content_of(f)
		seg = f["rel"].split("/")[-1]
		nodes.append(
			{
				"is_group": 0,
				"dir": f["dir_rel"],
				"parent_dir": f["dir_rel"],
				"source_path": f["path"],
				"landing_path": None,
				"title": _front_matter_title(meta)
				or _extract_title(content)
				or _humanize(seg.rsplit(".", 1)[0]),
				"slug": _front_matter_slug(meta) or seg.rsplit(".", 1)[0],
				"content": content,
				"is_published": _published_flag(meta),
				"order": _front_matter_order(meta),
				"seg": seg,
			}
		)

	root_landing = landings.get("")
	# Root group keeps its own title (from the live snapshot); only its body matters here.
	root_content = content_of(root_landing)[0] if root_landing else None
	root_landing_path = root_landing["path"] if root_landing else None

	return nodes, root_content, root_landing_path


# --------------------------------------------------------------------------- #
# Sidebar config (.wiki.yml / .wiki.json) structure override
# --------------------------------------------------------------------------- #
def load_wiki_config(
	repo: str, tree_entries: list[dict[str, Any]], docs_subdir: str | None = None, token: str | None = None
) -> dict[str, Any] | None:
	"""Return the parsed sidebar config from inside the docs folder, or ``None``.

	The config is ``.wiki.yml``/``.wiki.yaml`` (YAML) or ``.wiki.json`` (JSON) *in the
	docs folder* (or the repo root when no docs folder is set) — the docs folder is
	the root of the wiki's content, so its ``sidebar`` paths are relative to it. More
	than one config file, or a malformed one, raises rather than falling back to
	inference, so the sync records a clear error.
	"""
	prefix = (docs_subdir or "").strip("/")
	sha_by_path = {e.get("path"): e.get("sha") for e in tree_entries if e.get("type") == "blob"}
	found = [name for name in WIKI_CONFIG_FILENAMES if posixpath.join(prefix, name) in sha_by_path]
	if not found:
		return None
	if len(found) > 1:
		frappe.throw(_("Found {0}. Keep only one sidebar config file.").format(", ".join(found)))

	filename = found[0]
	raw = _fetch_blob(repo, sha_by_path[posixpath.join(prefix, filename)], token) or "{}"
	try:
		config = json.loads(raw) if filename.endswith(".json") else yaml.safe_load(raw)
	except (json.JSONDecodeError, yaml.YAMLError) as exc:
		frappe.throw(_("Invalid {0}: {1}").format(filename, str(exc)))
	if not isinstance(config, dict):
		frappe.throw(_("{0} must contain a mapping with a sidebar key.").format(filename))
	return config


def build_nodes_from_config(
	repo: str,
	tree_entries: list[dict[str, Any]],
	config: dict[str, Any],
	docs_subdir: str | None = None,
	token: str | None = None,
	space: frappe.Document | None = None,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
	"""Drive structure from the sidebar config's ``sidebar`` list (Astro Starlight-shaped).

	``sidebar`` is an ordered list; each entry is one of:

	* ``"intro.md"`` — a **bare path** leaf; its title is inferred (front matter →
	  H1 → humanized filename), exactly like the inference path.
	* ``{"label": "Intro", "page": "intro.md"}`` — an explicit leaf; ``label`` is
	  authoritative. (``{"Intro": "intro.md"}`` single-key form is accepted too.)
	* ``{"label": "Guides", "items": [ ... ]}`` — a group. (``{"Guides": [ ... ]}``
	  single-key form is accepted too.)
	* ``{"label": "Reference", "autogenerate": {"directory": "reference"}}`` —
	  **autogenerate** a subtree from a folder via the inference engine. With a
	  ``label`` the folder's contents nest under that group (the folder's
	  ``README``/``index`` becomes the group's landing); without one they splice
	  inline at this position. Curated entries and ``autogenerate`` can be mixed.
	* A group or labelled ``autogenerate`` may set ``"slug"`` for its URL segment;
	  without it the label is used.

	Paths are relative to the docs folder (``docs_subdir``) — the same folder the
	config lives in. Only referenced files are synced; a missing file is skipped.
	"""
	prefix = (docs_subdir or "").strip("/")
	sidebar = config.get("sidebar") or []
	sha_by_path = {e.get("path"): e.get("sha") for e in tree_entries if e.get("type") == "blob"}

	def full(rel: str) -> str:
		rel = (rel or "").strip("/")
		return f"{prefix}/{rel}" if prefix else rel

	nodes: list[dict[str, Any]] = []
	# Guards the single root landing: the first root-level README/index is served
	# at the space route; any later one falls back to a normal page (no collision).
	landing_taken = [False]
	# A monotonic counter rendered as a zero-padded seg: the existing sibling sort
	# in _sync_to_live then reproduces sidebar (document) order for free.
	order = [0]

	def next_seg() -> str:
		seg = f"{order[0]:06d}"
		order[0] += 1
		return seg

	def add_leaf(path: str | None, parent_dir: str, label: str | None = None) -> None:
		full_path = full(path or "")
		blob_sha = sha_by_path.get(full_path)
		if not blob_sha:
			return
		# An explicit/single-key label is authoritative; a bare path infers its
		# title (and the body is still stripped + image-rewritten + publish-gated).
		body, meta = strip_front_matter(_fetch_blob(repo, blob_sha, token))
		base = full_path.split("/")[-1].rsplit(".", 1)[0]
		# A root-level README/index stays a normal page but is routed at the space
		# root (/<space>/, not /<space>/index) — purely a routing tweak.
		is_landing = (
			not landing_taken[0]
			and parent_dir == ""
			and full_path.split("/")[-1].lower() in LANDING_BASENAMES
		)
		if is_landing:
			landing_taken[0] = True
		nodes.append(
			{
				"is_group": 0,
				"dir": parent_dir,
				"parent_dir": parent_dir,
				"source_path": full_path,
				"landing_path": None,
				"landing": is_landing,
				"title": label or _front_matter_title(meta) or _extract_title(body) or _humanize(base),
				"slug": _front_matter_slug(meta) or base,
				"content": _rewrite_image_links(body, full_path, repo, sha_by_path, space, token),
				"is_published": _published_flag(meta),
				"order": None,
				"seg": next_seg(),
			}
		)

	def add_group(label: str, parent_dir: str, slug: str | None = None) -> str:
		dir_key = f"{parent_dir}/{label}" if parent_dir else label
		nodes.append(
			{
				"is_group": 1,
				"dir": dir_key,
				"parent_dir": parent_dir,
				# No file backs a sidebar group, so its identity is the (stable)
				# sidebar title-chain; it carries no editable source.
				"source_path": f"{SIDEBAR_GROUP_SOURCE_PREFIX}#{dir_key}",
				"landing_path": None,
				"title": label,
				"slug": slug or label,
				"content": "",
				"is_published": 1,
				"order": None,
				"seg": next_seg(),
			}
		)
		return dir_key

	def add_autogenerate(
		directory: str | None, parent_dir: str, label: str | None, slug: str | None = None
	) -> None:
		sub_prefix = full(directory or "")
		inf_nodes, inf_root_content, inf_root_landing = build_nodes(
			repo, tree_entries, sub_prefix, token, space
		)
		if label:
			dir_key = f"{parent_dir}/{label}" if parent_dir else label
			nodes.append(
				{
					"is_group": 1,
					"dir": dir_key,
					"parent_dir": parent_dir,
					# Reuse the folder's README/index landing so the group gets
					# landing content + an "Edit on GitHub" target.
					"source_path": inf_root_landing or f"{SIDEBAR_GROUP_SOURCE_PREFIX}#{dir_key}",
					"landing_path": inf_root_landing,
					"title": label,
					"slug": slug or label,
					"content": inf_root_content or "",
					"is_published": 1,
					"order": None,
					"seg": next_seg(),
				}
			)
			attach_dir = dir_key
		else:
			attach_dir = parent_dir

		# Re-key the inferred dirs under a unique namespace so they can't collide
		# with the sidebar's title-chain dir keys, then attach them at attach_dir.
		ns = f"auto::{sub_prefix}"
		for node in inf_nodes:
			orig_parent = node["parent_dir"]
			node["parent_dir"] = attach_dir if orig_parent == "" else f"{ns}::{orig_parent}"
			node["dir"] = node["parent_dir"] if not node["is_group"] else f"{ns}::{node['dir']}"

		if not label:
			# Inline splice: the folder's top-level items interleave with the
			# surrounding sidebar entries, so give them counter segs in inferred
			# order (front-matter order, then filename) and drop the FM order key.
			top = [n for n in inf_nodes if n["parent_dir"] == attach_dir]
			top.sort(key=lambda n: (n.get("order") is None, n.get("order") or 0, n["seg"].lower()))
			for node in top:
				node["order"] = None
				node["seg"] = next_seg()

		nodes.extend(inf_nodes)

	def walk(entries: list[Any], parent_dir: str) -> None:
		if not isinstance(entries, list):
			return
		for entry in entries:
			if isinstance(entry, str):
				add_leaf(entry, parent_dir)
			elif isinstance(entry, dict):
				if isinstance(entry.get("autogenerate"), dict):
					add_autogenerate(
						entry["autogenerate"].get("directory"),
						parent_dir,
						entry.get("label"),
						entry.get("slug"),
					)
				elif isinstance(entry.get("items"), list):
					# A labelled group nests its items; a label-less one splices inline.
					child_dir = (
						add_group(entry["label"], parent_dir, entry.get("slug"))
						if entry.get("label")
						else parent_dir
					)
					walk(entry["items"], child_dir)
				elif entry.get("page") or entry.get("path"):
					add_leaf(entry.get("page") or entry.get("path"), parent_dir, label=entry.get("label"))
				elif len(entry) == 1:
					# Legacy single-key sugar: {"Title": "path.md"} or {"Title": [..]}.
					((key, value),) = entry.items()
					if isinstance(value, list):
						walk(value, add_group(key, parent_dir))
					elif isinstance(value, str):
						add_leaf(value, parent_dir, label=key)

	walk(sidebar, "")
	return nodes, None, None


# --------------------------------------------------------------------------- #
# Apply to live tree (drives the existing merge applier)
# --------------------------------------------------------------------------- #
def _blob_content(item: dict[str, Any]) -> str:
	blob = item.get("content_blob")
	if not blob:
		return ""
	return frappe.db.get_value("Wiki Content Blob", blob, "content") or ""


def _sync_to_live(
	space: frappe.Document,
	nodes: list[dict[str, Any]],
	root_content: str | None,
	root_source_path: str | None = None,
	source_commit: str | None = None,
) -> dict[str, int]:
	"""Build a target revision from inferred nodes and apply it to the live tree.

	Returns the change counts (``created``/``updated``/``deleted``/``moved``) the
	apply produced, so the caller can record them on the sync log.
	"""
	space = lock_wiki_space(space.name)
	live_revision = create_revision_from_live_tree(
		space.name, message="git-sync: live snapshot", parent_revision=space.main_revision
	)
	prev_items = get_revision_item_map(live_revision.name)

	root_doc_key = frappe.db.get_value("Wiki Document", space.root_group, "doc_key")
	root_prev = prev_items.get(root_doc_key)

	root_lft, root_rgt = frappe.db.get_value("Wiki Document", space.root_group, ["lft", "rgt"])
	live_docs = frappe.get_all(
		"Wiki Document",
		fields=["name", "doc_key", "source_path"],
		filters=[["lft", ">=", root_lft], ["rgt", "<=", root_rgt]],
		limit=0,
	)
	# Exclude the root group: it's structural, and a node must never adopt its
	# doc_key via a shared source_path (that key is pre-seeded in route_for and
	# would skip slug/route assignment).
	src_to_key = {d.source_path: d.doc_key for d in live_docs if d.source_path and d.doc_key != root_doc_key}

	# Stable identity: reuse the doc_key already bound to this source_path.
	group_key_by_dir: dict[str, str] = {}
	for node in nodes:
		node["doc_key"] = src_to_key.get(node["source_path"]) or frappe.generate_hash(length=12)
		if node["is_group"]:
			group_key_by_dir[node["dir"]] = node["doc_key"]

	node_by_key = {node["doc_key"]: node for node in nodes}
	for node in nodes:
		parent_dir = node["parent_dir"]
		node["parent_key"] = (
			root_doc_key if parent_dir == "" else group_key_by_dir.get(parent_dir, root_doc_key)
		)

	# Routes computed top-down so a re-sync of unchanged content is a true no-op.
	slug_for: dict[str, str] = {}
	route_for: dict[str, str] = {root_doc_key: space.route}
	used_routes: set[str] = {space.route}

	def resolve_route(node: dict[str, Any]) -> str:
		key = node["doc_key"]
		if key in route_for:
			return route_for[key]
		# A root landing leaf (README/index) is served at the space route itself —
		# /<space>/, not /<space>/index — while staying a normal sidebar page.
		if node.get("landing"):
			slug_for[key] = cleanup_page_name(node.get("slug") or node["title"]).replace("_", "-") or "page"
			route_for[key] = space.route
			used_routes.add(space.route)
			return space.route
		slug = cleanup_page_name(node.get("slug") or node["title"]).replace("_", "-") or "page"
		parent_key = node["parent_key"]
		parent_route = space.route if parent_key == root_doc_key else resolve_route(node_by_key[parent_key])
		# Guarantee a unique route: deduplicate with a numeric suffix so one
		# collision (same slug under a parent) can't fail the whole sync.
		base = f"{parent_route}/{slug}"
		route, n = base, 2
		while route in used_routes:
			route = f"{base}-{n}"
			n += 1
		used_routes.add(route)
		slug_for[key] = slug
		route_for[key] = route
		return route

	# Stable order (by source_path) → suffix assignment is reproducible across syncs.
	for node in sorted(nodes, key=lambda n: n["source_path"]):
		resolve_route(node)

	# Now that every route is known, rewrite repo-relative page links (e.g.
	# `[x](other.md)`) to their live wiki routes so they resolve in the reader.
	# Deterministic routes ⇒ the rewrite is stable across re-syncs (no churn).
	src_to_route = {node["source_path"]: route_for[node["doc_key"]] for node in nodes}
	if root_source_path:
		src_to_route[root_source_path] = space.route
	link_targets = get_link_targets(src_to_route)
	docs_root = (space.docs_subdir or "").strip("/")
	for node in nodes:
		node["content"] = _rewrite_internal_links(
			strip_title_heading(node["content"], node["title"]), node["source_path"], link_targets, docs_root
		)
	if root_content and root_source_path:
		root_content = _rewrite_internal_links(root_content, root_source_path, link_targets, docs_root)

	# Sibling order: nodes with an explicit front-matter order come first, sorted
	# by that number; the rest fall back to alphabetical (the sidebar config path
	# carries no order, so its zero-padded `seg` counter drives order as before).
	def _order_key(node: dict[str, Any]) -> tuple[int, float, str]:
		order = node.get("order")
		if order is None:
			return (1, 0.0, node["seg"].lower())
		return (0, order, node["seg"].lower())

	siblings: dict[str, list[dict[str, Any]]] = defaultdict(list)
	for node in nodes:
		siblings[node["parent_key"]].append(node)
	for group in siblings.values():
		group.sort(key=_order_key)
		for index, node in enumerate(group):
			node["sort_order"] = index

	items = []
	if root_prev:
		# Root group is mirrored unchanged unless the repo root carries a landing file.
		items.append(
			{
				**root_prev,
				"is_group": 1,
				"parent_key": None,
				"content": root_content if root_content is not None else _blob_content(root_prev),
			}
		)
	for node in nodes:
		key = node["doc_key"]
		items.append(
			{
				"doc_key": key,
				"title": node["title"],
				"slug": slug_for[key],
				"route": route_for[key],
				"is_group": node["is_group"],
				"is_published": node.get("is_published", 1),
				"parent_key": node["parent_key"],
				"order_index": node["sort_order"],
				"content": node["content"],
			}
		)
	blobs = get_or_create_content_blobs(item["content"] or "" for item in items)
	target = create_revision(
		space.name,
		{
			item["doc_key"]: {
				**item,
				"is_tab": 0,
				"tab_icon": None,
				"is_external_link": 0,
				"external_url": None,
				"content_blob": blobs[item["content"] or ""],
			}
			for item in items
		},
		live_revision.name,
		message="git-sync: repo snapshot",
		source_commit=source_commit,
		is_merge=1,
	)

	counts = _diff_counts(prev_items, get_revision_item_map(target.name))

	frappe.flags.in_apply_merge_revision = True
	# Tells `document_created` a repo wrote these pages, not a person.
	frappe.flags.in_wiki_git_sync = True
	try:
		_apply_merge_changes_only(space, target, prev_items)
	finally:
		frappe.flags.in_apply_merge_revision = False
		frappe.flags.in_wiki_git_sync = False

	# Wiki Revision Item carries no source_path, so stamp it back onto live docs.
	# Resolve every doc_key → name in one query rather than one lookup per node.
	key_to_name = {
		d.doc_key: d.name
		for d in frappe.get_all(
			"Wiki Document",
			filters={"doc_key": ["in", [node["doc_key"] for node in nodes]]},
			fields=["name", "doc_key"],
			limit=0,
		)
	}
	for node in nodes:
		name = key_to_name.get(node["doc_key"])
		if name:
			frappe.db.set_value(
				"Wiki Document", name, "source_path", node["source_path"], update_modified=False
			)

	return counts


def _diff_counts(
	prev_items: dict[str, dict[str, Any]], new_items: dict[str, dict[str, Any]]
) -> dict[str, int]:
	"""Classify the prev→target delta into created/updated/deleted/moved counts.

	Reuses the merge applier's own classification so the numbers match what it
	actually applies. A re-parented page (changed ``parent_key``) is a *move*; any
	other structural or content edit is an *update*.
	"""
	changed = changed_doc_keys(prev_items, new_items)
	content_only, structural, added, deleted = _classify_changes(prev_items, new_items, changed)
	moved = {
		k for k in structural if (prev_items.get(k) or {}).get("parent_key") != new_items[k].get("parent_key")
	}
	return {
		"created": len(added),
		"updated": len(content_only) + len(structural) - len(moved),
		"deleted": len(deleted),
		"moved": len(moved),
	}


# --------------------------------------------------------------------------- #
# Entry point (enqueued by Wiki Space.sync_now)
# --------------------------------------------------------------------------- #
def sync_space(
	space_name: str, token: str | None = None, trigger: str = "Manual", folder: LocalFolder | None = None
) -> None:
	"""Sync one git-synced Wiki Space from its GitHub repo, or from ``folder`` on disk. Safe to enqueue.

	``trigger`` records what kicked the run (``Manual`` button vs ``Webhook`` push)
	so the sync log surfaces real-time delivery.
	"""
	if not frappe.db.get_value("Wiki Space", space_name, "git_synced"):
		return

	with _sync_turn(space_name) as is_my_turn:
		if is_my_turn:
			_run_sync(space_name, token, trigger, folder)
			_commit_job()


def _run_sync(space_name: str, token: str | None, trigger: str, folder: LocalFolder | None) -> None:
	if _is_background_job():
		see_latest_rows_after_lock_wait()
		frappe.db.set_value("Wiki Space", space_name, "last_sync_status", "Running", update_modified=False)
	_close_interrupted_sync_logs(space_name)
	log_name = _start_sync_log(space_name, trigger)
	# Emit immediately (not after_commit) so anyone viewing the space sees the
	# in-progress state right away rather than at job end.
	_publish_sync_status(space_name, "Running", after_commit=False)
	_commit_job()

	space = frappe.get_doc("Wiki Space", space_name)
	if not folder and (not space.repo_full_name or not space.branch):
		message = _("Repository and branch are required for git sync.")
		_record_error(space_name, message)
		_finalize_sync_log(log_name, "Error", error=message)
		return

	try:
		# Private repos: mint a short-lived installation token on demand (never stored).
		if token is None and not folder and space.github_installation_id:
			from wiki.api.github import installation_access_token

			token = installation_access_token(space.github_installation_id)

		repo = folder or space.repo_full_name
		head_sha = _fetch_head_sha(repo, space.branch, token)
		if head_sha and head_sha == space.last_synced_commit_sha:
			_record_success(space_name, head_sha)
			_finalize_sync_log(log_name, "No Change", commit_sha=head_sha)
			return

		tree = _fetch_tree(repo, head_sha, token)
		config = load_wiki_config(repo, tree, space.docs_subdir, token)
		if config and config.get("sidebar"):
			nodes, root_content, _root_landing = build_nodes_from_config(
				repo, tree, config, space.docs_subdir, token, space=space
			)
		else:
			nodes, root_content, _root_landing = build_nodes(
				repo, tree, space.docs_subdir, token, space=space
			)
		# Keeps the imported images if a later step fails, and lets `lock_wiki_space` see the latest rows.
		_commit_job()
		counts = _sync_to_live(space, nodes, root_content, _root_landing, head_sha)
		_record_config(space_name, config)
		_delete_unused_images(space)
		_record_success(space_name, head_sha)
		_finalize_sync_log(log_name, "Success", commit_sha=head_sha, counts=counts)
	except Exception as exception:
		# Error visibility is enough for the walking skeleton; partial-failure
		# rollback is still deferred.
		capture("github_sync_failed", error_kind=error_kind(exception), trigger=trigger.lower())
		frappe.log_error(title=f"Wiki Git Sync failed: {space_name}")
		error = frappe.get_traceback(with_context=False)
		_record_error(space_name, error)
		_finalize_sync_log(log_name, "Error", error=error)


@contextmanager
def _sync_turn(space_name: str) -> Iterator[bool]:
	"""Let one sync of a space run at a time. The OS drops these locks if the worker dies.

	One background job waits for the running sync. Any other job gets ``False`` and can
	stop: the job that waits has yet to look up the newest commit, so it covers them all.
	"""
	lock_path = get_site_path(LOCKS_DIR, f"wiki_git_sync_{space_name}")
	running = FileLock(f"{lock_path}.lock")
	next_in_line = FileLock(f"{lock_path}_next.lock")

	if _is_background_job():
		try:
			next_in_line.acquire(timeout=0)
		except Timeout:
			yield False
			return
		try:
			# Ends this job's snapshot, so that it reads what the running sync wrote.
			_commit_job()
			running.acquire()
		finally:
			next_in_line.release()
	else:
		try:
			running.acquire(timeout=0)
		except Timeout:
			frappe.throw(_("This space is already syncing. Try again when the sync is done."))

	try:
		yield True
	finally:
		running.release()


def _is_background_job() -> bool:
	return bool(getattr(frappe.local, "job", None))


def _commit_job() -> None:
	"""Commit when a background job owns the transaction. An inline caller commits its own."""
	if _is_background_job():
		frappe.db.commit()  # nosemgrep: frappe-manual-commit


def preview_local_docs(path: str | Path, route: str, space_name: str | None = None) -> frappe.Document:
	"""Sync a docs folder on disk into the git-synced space at ``route``, creating the space if needed.

	Developer mode only: it is for authors who want to see their docs before they push.
	"""
	if not frappe.conf.developer_mode:
		frappe.throw(_("Previewing local docs needs developer mode."))

	docs_subdir = frappe.db.get_value("Wiki Space", {"route": route.strip("/")}, "docs_subdir")
	folder = LocalFolder(path, docs_subdir)
	space = get_local_preview_space(route, space_name)
	sync_space(space.name, trigger="Local", folder=folder)
	space.reload()
	return space


def get_local_preview_space(route: str, space_name: str | None = None) -> frappe.Document:
	"""The git-synced space at ``route``. A new one is created when the route is free."""
	route = route.strip("/")
	existing = frappe.db.get_value("Wiki Space", {"route": route}, ["name", "git_synced"], as_dict=True)
	if existing and not existing.git_synced:
		frappe.throw(
			_("The space at /{0} is not git-synced, so a preview cannot replace its pages.").format(route)
		)
	if existing:
		return frappe.get_doc("Wiki Space", existing.name)

	return frappe.get_doc(
		{
			"doctype": "Wiki Space",
			"space_name": space_name or space_name_from_route(route),
			"route": route,
			"git_synced": 1,
			"is_published": 1,
		}
	).insert()


def _publish_sync_status(space_name: str, status: str, after_commit: bool = True) -> None:
	"""Broadcast a sync state change so open clients update live (no polling).

	Terminal states emit ``after_commit`` so a client that reloads on the event
	reads the freshly-committed doc.
	"""
	# Intentionally site-wide (no room): any user viewing the space — and
	# webhook-triggered syncs that carry no client/user context — must receive it.
	# The payload is non-sensitive (just the space name + status).
	# nosemgrep: frappe-realtime-pick-room
	frappe.publish_realtime(
		"wiki_git_sync_update",
		{"space": space_name, "status": status},
		after_commit=after_commit,
	)


def _record_success(space_name: str, commit_sha: str) -> None:
	frappe.db.set_value(
		"Wiki Space",
		space_name,
		{
			"last_sync_status": "Success",
			"last_synced_commit_sha": commit_sha,
			"last_sync_time": now_datetime(),
			"last_sync_error": None,
		},
		update_modified=False,
	)
	_publish_sync_status(space_name, "Success")


def _record_config(space_name: str, config: dict[str, Any] | None) -> None:
	"""Persist the latest loaded sidebar config (as pretty-printed JSON) for the settings preview."""
	frappe.db.set_value(
		"Wiki Space",
		space_name,
		"wiki_config",
		frappe.as_json(config, indent=2) if config else "",
		update_modified=False,
	)


def _record_error(space_name: str, error: str) -> None:
	frappe.db.set_value(
		"Wiki Space",
		space_name,
		{
			"last_sync_status": "Error",
			"last_sync_time": now_datetime(),
			"last_sync_error": (error or "")[:5000],
		},
		update_modified=False,
	)
	_publish_sync_status(space_name, "Error")


# --------------------------------------------------------------------------- #
# Sync log (one row per run, observable in the Git Sync panel)
# --------------------------------------------------------------------------- #
def _start_sync_log(space_name: str, trigger: str = "Manual") -> str:
	log = frappe.new_doc("Wiki Git Sync Log")
	log.wiki_space = space_name
	log.status = "Running"
	log.trigger = trigger
	log.started_at = now_datetime()
	log.insert(ignore_permissions=True)
	return log.name


def _close_interrupted_sync_logs(space_name: str) -> None:
	"""Only one sync runs at a time, so a log that still says Running belongs to a dead worker."""
	interrupted = {"wiki_space": space_name, "status": "Running"}
	if not frappe.db.exists("Wiki Git Sync Log", interrupted):
		return
	frappe.db.set_value(
		"Wiki Git Sync Log",
		interrupted,
		{
			"status": "Error",
			"finished_at": now_datetime(),
			"error": _("The sync stopped before it was done. The server or its worker may have restarted."),
		},
		update_modified=False,
	)


def _finalize_sync_log(
	log_name: str,
	status: str,
	commit_sha: str | None = None,
	counts: dict[str, int] | None = None,
	error: str | None = None,
) -> None:
	counts = counts or {}
	frappe.db.set_value(
		"Wiki Git Sync Log",
		log_name,
		{
			"status": status,
			"finished_at": now_datetime(),
			"commit_sha": commit_sha,
			"created_count": counts.get("created", 0),
			"updated_count": counts.get("updated", 0),
			"deleted_count": counts.get("deleted", 0),
			"moved_count": counts.get("moved", 0),
			"error": (error or "")[:5000] or None,
		},
		update_modified=False,
	)
