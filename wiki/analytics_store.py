# Copyright (c) 2026, Frappe and Contributors
# For license information, please see license.txt

"""DuckDB mirror of `Web Page View`, and the aggregate queries the dashboard runs against it.

`Web Page View` stays the source of truth: this is a derived cache that a cron refills, and it can be
deleted at any time. The counting lives here because the numbers are columnar work -- grouped
counts and a first-view window over the whole log -- that MariaDB did badly enough to need a
rollup table, an extra index and a response cache to stay usable.
"""

import os
import threading
import time
from datetime import date, datetime

import duckdb
import frappe

TABLE = "web_page_views"
DERIVED = "page_views"
FIELDS = ["name", "creation", "path", "referrer", "visitor_id"]
PAGE_SIZE = 20000
INSERT_CHUNK = 1000
INTERVALS = {"daily": "day", "weekly": "week", "monthly": "month"}

# DuckDB has no error type for a file in use, only these messages: from another process, then from this one.
FILE_IN_USE = ("lock", "different configuration", "already attached")

# DuckDB refuses a read-only connection while the same process holds a read-write one to the file,
# so threads that find the file missing create it one at a time.
_creating = threading.Lock()


def database_path() -> str:
	return os.path.join(frappe.get_site_path(), "wiki_analytics.duckdb")


SCHEMA = (
	f"""
	CREATE TABLE IF NOT EXISTS {TABLE} (
		name VARCHAR PRIMARY KEY,
		creation TIMESTAMP,
		path VARCHAR,
		referrer VARCHAR,
		visitor_id VARCHAR
	)
	""",
	f"""
	CREATE TABLE IF NOT EXISTS {DERIVED} (
		creation TIMESTAMP,
		path VARCHAR,
		referrer_host VARCHAR,
		is_new_visitor INTEGER
	)
	""",
)

# The rows from `$since` on. A row is a visitor's first view when it is first among those rows
# and the visitor has none before `$since`, so rows older than that never need deriving again.
DERIVE = f"""
	INSERT INTO {DERIVED}
	SELECT
		creation,
		path,
		CASE
			WHEN referrer LIKE '%://%' THEN split_part(split_part(referrer, '://', 2), '/', 1)
			ELSE ''
		END AS referrer_host,
		CAST(
			visitor_id <> ''
			AND row_number() OVER (PARTITION BY visitor_id ORDER BY creation, name) = 1
			AND NOT EXISTS (
				SELECT 1 FROM {TABLE} earlier
				WHERE earlier.visitor_id = {TABLE}.visitor_id AND earlier.creation < $since
			)
			AS INTEGER
		) AS is_new_visitor
	FROM {TABLE}
	WHERE creation >= $since
"""


def apply_schema(db) -> None:
	for statement in SCHEMA:
		db.execute(statement)


def _open(read_only: bool, retries: int = 8, retry_delay: float = 0.25):
	"""Connect to the site's analytics file, retrying while another connection keeps it in use.

	Concurrent read-only connections coexist, but a read-write one excludes them, both across
	processes and between threads of one process. Queries open read-only so dashboard requests
	don't lock each other out, and both kinds retry to ride out the other.
	"""
	for attempt in range(retries):
		try:
			return duckdb.connect(database_path(), read_only=read_only)
		except (duckdb.IOException, duckdb.ConnectionException, duckdb.BinderException) as e:
			in_use = any(reason in str(e).lower() for reason in FILE_IN_USE)
			if not in_use or attempt == retries - 1:
				raise
			time.sleep(retry_delay)


class writer:
	"""Read-write connection with the schema in place."""

	def __enter__(self):
		# Overlapping readers can keep the file in use for seconds, and ingestion can outwait them.
		self.db = _open(read_only=False, retries=40)
		apply_schema(self.db)
		return self.db

	def __exit__(self, *exc):
		self.db.close()


class reader:
	"""Read-only connection. Creates the file first if no ingestion has ever run, since
	DuckDB cannot open a missing database read-only."""

	def __enter__(self):
		with _creating:
			if not os.path.exists(database_path()):
				with writer():
					pass
		self.db = _open(read_only=True)
		return self.db

	def __exit__(self, *exc):
		self.db.close()


def ingest() -> int:
	"""Mirror `Web Page View` rows from the newest second already held, and return how many
	rows that added.

	The whole of that second is re-read rather than skipped past: `Web Page View` names are
	random, so a row logged in the same second as the high-water mark can sort before it, and
	paging past it would lose the row for good. Re-offered rows cost a primary key conflict.

	Rows older than the mark are never looked at, so a backdated `creation` is invisible to
	this path. A backfill, or a test that backdates rows, has to call `rebuild` instead.

	Only the rows from that second on are derived again. Deriving the whole log would hold the
	write lock for longer than readers retry once it reaches a few million rows.
	"""
	with writer() as db:
		since = db.execute(f"SELECT MAX(creation) FROM {TABLE}").fetchone()[0]
		mirrored, derived = db.execute(
			f"SELECT (SELECT COUNT(*) FROM {TABLE}), (SELECT COUNT(*) FROM {DERIVED})"
		).fetchone()
		copied = _copy_rows(db, since)
		if mirrored != derived:
			_derive(db)
		elif copied:
			_derive(db, since)
		return copied


def rebuild() -> int:
	"""Empty the mirror and copy the whole log back in."""
	with writer() as db:
		db.execute(f"DROP TABLE IF EXISTS {DERIVED}")
		db.execute(f"DROP TABLE IF EXISTS {TABLE}")
		apply_schema(db)
		copied = _copy_rows(db, None)
		_derive(db)
		return copied


def _derive(db, since: datetime | None = None) -> None:
	"""Derive the rows from `since` on, or every row when there is no high-water mark."""
	since = since or datetime.min
	db.execute(f"DELETE FROM {DERIVED} WHERE creation >= ?", [since])
	db.execute(DERIVE, {"since": since})


def page_view_source():
	"""Return the query builder, table and connection that hold `Web Page View` rows.

	Frappe develop keeps them in a SQLite log database (frappe/frappe#43000), while older
	versions keep them in the site database.
	"""
	try:
		from frappe.utils.logging import get_log_db, is_log_doctype, log_table
	except ImportError:
		is_log_doctype = None

	if is_log_doctype and is_log_doctype("Web Page View"):
		qb, view = log_table("Web Page View")
		return qb, view, get_log_db()
	return frappe.qb, frappe.qb.DocType("Web Page View"), frappe.db


def _copy_rows(db, since) -> int:
	columns = ", ".join(FIELDS)
	marks = "?, TRY_CAST(? AS TIMESTAMP), ?, ?, COALESCE(?, '')"
	qb, view, source = page_view_source()
	page = qb.from_(view).select(*FIELDS).orderby(view.creation).orderby(view.name).limit(PAGE_SIZE)
	held_before = db.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
	cursor = None

	db.begin()
	while True:
		if cursor:
			# The log database stores `creation` as text, and pypika renders a datetime with a `T`.
			creation, name = str(cursor[0]), cursor[1]
			query = page.where(
				(view.creation > creation) | ((view.creation == creation) & (view.name > name))
			)
		elif since:
			query = page.where(view.creation >= str(since))
		else:
			query = page

		rows = source.sql(query)
		if not rows:
			break

		for start in range(0, len(rows), INSERT_CHUNK):
			batch = rows[start : start + INSERT_CHUNK]
			placeholders = ", ".join([f"({marks})"] * len(batch))
			db.execute(
				f"INSERT OR IGNORE INTO {TABLE} ({columns}) VALUES {placeholders}",
				[field for row in batch for field in row],
			)
		if len(rows) < PAGE_SIZE:
			break
		cursor = (rows[-1][FIELDS.index("creation")], rows[-1][FIELDS.index("name")])
	db.commit()

	return db.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0] - held_before


def ingest_recent_views() -> None:
	"""Scheduled entry point."""
	if count := ingest():
		frappe.logger().info(f"Mirrored {count} Web Page View rows into DuckDB")


def known_paths() -> list[str]:
	"""Every path in the log, for resolving which of them sit under a space's route."""
	with reader() as db:
		rows = db.execute(f"SELECT DISTINCT path FROM {DERIVED}").fetchall()
		return [path for (path,) in rows if path]


def site_activity(start, end) -> tuple[int, int]:
	"""Views and distinct visitors across every path, for the telemetry scan.

	Unscoped by path on purpose: the scan asks how much this site is read at all,
	not how one space is doing.
	"""
	with reader() as db:
		views, visitors = db.execute(
			f"SELECT COUNT(*), COUNT(DISTINCT NULLIF(visitor_id, '')) FROM {TABLE}"
			" WHERE creation >= ? AND creation < ?",
			[start, end],
		).fetchone()
	return int(views or 0), int(visitors or 0)


def _in_scope(start: date, end: date, paths: tuple[str, ...]) -> tuple[str, list]:
	"""Rows inside the inclusive date range and on one of `paths`."""
	if not paths:
		return "false", []
	marks = ", ".join(["?"] * len(paths))
	clause = (
		f"creation >= CAST(? AS DATE) AND creation < CAST(? AS DATE) + INTERVAL 1 DAY"
		f" AND path IN ({marks})"
	)
	return clause, [start, end, *paths]


def totals(start: date, end: date, paths: tuple[str, ...]) -> tuple[int, int]:
	where, params = _in_scope(start, end, paths)
	with reader() as db:
		views, new = db.execute(
			f"SELECT COUNT(*), COALESCE(SUM(is_new_visitor), 0) FROM {DERIVED} WHERE {where}", params
		).fetchone()
	return int(views or 0), int(new or 0)


def series(start: date, end: date, paths: tuple[str, ...], interval: str) -> dict[date, tuple[int, int]]:
	"""Views and new visitors per bucket start. DuckDB truncates to Monday, as ISO weeks do."""
	where, params = _in_scope(start, end, paths)
	with reader() as db:
		rows = db.execute(
			f"""
			SELECT CAST(date_trunc('{INTERVALS[interval]}', creation) AS DATE) AS bucket,
				COUNT(*), COALESCE(SUM(is_new_visitor), 0)
			FROM {DERIVED}
			WHERE {where}
			GROUP BY bucket
			""",
			params,
		).fetchall()
	return {bucket: (int(views), int(new)) for bucket, views, new in rows}


def top_paths(start: date, end: date, paths: tuple[str, ...], limit: int) -> list[tuple[str, int]]:
	where, params = _in_scope(start, end, paths)
	with reader() as db:
		rows = db.execute(
			f"""
			SELECT path, COUNT(*) AS views FROM {DERIVED} WHERE {where}
			GROUP BY path ORDER BY views DESC, path LIMIT {int(limit)}
			""",
			params,
		).fetchall()
	return [(path, int(views)) for path, views in rows]


def top_referrers(
	start: date, end: date, paths: tuple[str, ...], own_host: str, limit: int
) -> list[tuple[str, int]]:
	where, params = _in_scope(start, end, paths)
	with reader() as db:
		rows = db.execute(
			f"""
			SELECT referrer_host, COUNT(*) AS views FROM {DERIVED}
			WHERE ({where}) AND referrer_host <> ?
			GROUP BY referrer_host ORDER BY views DESC, referrer_host LIMIT {int(limit)}
			""",
			[*params, own_host],
		).fetchall()
	return [(host, int(views)) for host, views in rows]


def views_by_path(start: date, end: date) -> dict[str, tuple[int, int]]:
	"""Every path's views and new visitors in the range, for the wiki-wide overview."""
	with reader() as db:
		rows = db.execute(
			f"""
			SELECT path, COUNT(*), COALESCE(SUM(is_new_visitor), 0)
			FROM {DERIVED}
			WHERE creation >= CAST(? AS DATE) AND creation < CAST(? AS DATE) + INTERVAL 1 DAY
			GROUP BY path
			""",
			[start, end],
		).fetchall()
	return {path: (int(views), int(new)) for path, views, new in rows if path}


def views_by_referrer(start: date, end: date, paths: tuple[str, ...], own_host: str) -> dict[str, int]:
	"""Every referrer host's views in the range, for the wiki-wide overview."""
	where, params = _in_scope(start, end, paths)
	with reader() as db:
		rows = db.execute(
			f"""
			SELECT referrer_host, COUNT(*) FROM {DERIVED}
			WHERE ({where}) AND referrer_host <> ?
			GROUP BY referrer_host
			""",
			[*params, own_host],
		).fetchall()
	return {host: int(views) for host, views in rows}
