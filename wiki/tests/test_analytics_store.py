# Copyright (c) 2026, Frappe and Contributors
# See license.txt

import os
import tempfile
import threading
from unittest.mock import patch

import duckdb
import frappe
from frappe.utils import getdate

from wiki import analytics_store as store
from wiki.tests import WikiTestCase as IntegrationTestCase

MARCH = (getdate("2026-03-01"), getdate("2026-03-31"))
MARCH_2031 = (getdate("2031-03-01"), getdate("2031-03-31"))


def _page_views():
	_, _, connection = store.page_view_source()
	return connection


def _log(path: str, creation: str, visitor_id: str | None = None, referrer: str | None = None) -> str:
	view = frappe.get_doc(
		{"doctype": "Web Page View", "path": path, "visitor_id": visitor_id, "referrer": referrer}
	).insert(ignore_permissions=True)
	_page_views().sql(
		"UPDATE `tabWeb Page View` SET creation = %(creation)s WHERE name = %(name)s",
		{"creation": creation, "name": view.name},
	)
	return view.name


class TestAnalyticsStore(IntegrationTestCase):
	def setUp(self):
		_page_views().delete("Web Page View", {"path": ("like", "store%")})
		store.rebuild()

	def tearDown(self):
		_page_views().delete("Web Page View", {"path": ("like", "store%")})
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		store.rebuild()

	def test_counts_a_visitors_first_view_only_once(self):
		_log("store/a", "2026-03-10 09:00:00", visitor_id="v1")
		_log("store/b", "2026-03-10 09:05:00", visitor_id="v1")
		_log("store/a", "2026-03-11 09:00:00", visitor_id="v2")
		store.rebuild()

		self.assertEqual(store.totals(*MARCH, ("store/a", "store/b")), (3, 2))

	def test_a_visitor_whose_first_view_predates_the_range_is_not_new_in_it(self):
		_log("store/a", "2026-02-01 09:00:00", visitor_id="v1")
		_log("store/a", "2026-03-10 09:00:00", visitor_id="v1")
		store.rebuild()

		# The first view is a property of the whole log, so March sees a returning visitor.
		self.assertEqual(store.totals(*MARCH, ("store/a",)), (1, 0))

	def test_views_without_a_visitor_id_are_never_new(self):
		_log("store/a", "2026-03-10 09:00:00")
		_log("store/a", "2026-03-10 09:01:00", visitor_id="")
		store.rebuild()

		self.assertEqual(store.totals(*MARCH, ("store/a",)), (2, 0))

	def test_same_second_views_pick_one_first_view_by_name(self):
		names = sorted(_log("store/a", "2026-03-10 09:00:00", visitor_id="v1") for _ in range(3))
		store.rebuild()

		self.assertEqual(store.totals(*MARCH, ("store/a",)), (3, 1))
		self.assertEqual(len(set(names)), 3)

	def test_range_is_inclusive_of_both_days(self):
		_log("store/a", "2026-02-28 23:59:59")
		_log("store/a", "2026-03-01 00:00:00")
		_log("store/a", "2026-03-31 23:59:59")
		_log("store/a", "2026-04-01 00:00:00")
		store.rebuild()

		self.assertEqual(store.totals(*MARCH, ("store/a",))[0], 2)

	def test_referrer_host_keeps_the_port_and_skips_non_urls(self):
		_log("store/a", "2026-03-10 09:00:00", referrer="https://www.google.com/search?q=a")
		_log("store/a", "2026-03-10 09:01:00", referrer="https://www.google.com/")
		_log("store/a", "2026-03-10 09:02:00", referrer="http://localhost:8000/docs")
		_log("store/a", "2026-03-10 09:03:00", referrer="not a url")
		_log("store/a", "2026-03-10 09:04:00", referrer="")
		store.rebuild()

		hosts = store.top_referrers(*MARCH, ("store/a",), "excluded.example.com", 10)

		self.assertEqual(hosts, [("", 2), ("www.google.com", 2), ("localhost:8000", 1)])

	def test_own_host_is_dropped_from_referrers(self):
		_log("store/a", "2026-03-10 09:00:00", referrer="https://wiki.example.com/store/b")
		_log("store/a", "2026-03-10 09:01:00", referrer="https://github.com/frappe/wiki")
		store.rebuild()

		hosts = store.top_referrers(*MARCH, ("store/a",), "wiki.example.com", 10)

		self.assertEqual(hosts, [("github.com", 1)])

	def test_weekly_buckets_start_on_monday(self):
		_log("store/a", "2026-03-03 09:00:00")  # Tuesday
		_log("store/a", "2026-03-09 00:00:00")  # the next Monday
		store.rebuild()

		buckets = store.series(*MARCH, ("store/a",), "weekly")

		self.assertEqual(sorted(buckets), [getdate("2026-03-02"), getdate("2026-03-09")])

	def test_an_empty_scope_counts_nothing(self):
		_log("store/a", "2026-03-10 09:00:00")
		store.rebuild()

		self.assertEqual(store.totals(*MARCH, ()), (0, 0))
		self.assertEqual(store.top_paths(*MARCH, (), 10), [])

	def test_ingest_picks_up_a_row_logged_in_the_same_second_as_the_last_one_mirrored(self):
		# Dated past every other row on the site, so the mirror's high-water mark is store/a.
		_log("store/a", "2031-03-10 09:00:00")
		store.rebuild()

		# Names are random, so store/b may sort either side of store/a inside that second.
		_log("store/b", "2031-03-10 09:00:00")

		self.assertEqual(store.ingest(), 1)
		self.assertEqual(store.ingest(), 0)
		self.assertEqual(store.totals(*MARCH_2031, ("store/a", "store/b"))[0], 2)

	def test_ingest_counts_new_visitors_against_views_mirrored_earlier(self):
		# Fresh ids: other suites log views as v1 and v2 too.
		returning, first_time = frappe.generate_hash(), frappe.generate_hash()
		_log("store/a", "2031-03-10 09:00:00", visitor_id=returning)
		store.rebuild()

		_log("store/a", "2031-03-10 09:05:00", visitor_id=returning)
		_log("store/a", "2031-03-10 09:06:00", visitor_id=first_time)
		_log("store/a", "2031-03-10 09:07:00", visitor_id=first_time)
		store.ingest()

		self.assertEqual(store.totals(*MARCH_2031, ("store/a",)), (4, 2))

	def test_ingest_leaves_rows_before_the_high_water_mark_alone(self):
		_log("store/a", "2031-03-10 09:00:00")
		_log("store/a", "2031-03-10 09:05:00")
		store.rebuild()

		# Marks the older row, so deriving it again would be visible.
		with store.writer() as db:
			db.execute(
				f"UPDATE {store.DERIVED} SET path = 'store/untouched' WHERE creation < '2031-03-10 09:05:00'"
			)
		_log("store/a", "2031-03-10 09:10:00")
		store.ingest()

		self.assertEqual(store.totals(*MARCH_2031, ("store/untouched",))[0], 1)
		self.assertEqual(store.totals(*MARCH_2031, ("store/a",))[0], 2)

	def test_first_ingest_into_an_empty_mirror_derives_every_row(self):
		_log("store/a", "2031-03-10 09:00:00")
		with store.writer() as db:
			db.execute(f"DROP TABLE {store.DERIVED}")
			db.execute(f"DROP TABLE {store.TABLE}")

		store.ingest()

		self.assertEqual(store.totals(*MARCH_2031, ("store/a",))[0], 1)

	def test_ingest_derives_again_when_the_derived_table_is_short(self):
		_log("store/a", "2031-03-10 09:00:00")
		store.rebuild()

		# What an upgrade leaves behind: rows mirrored, nothing derived from them yet.
		with store.writer() as db:
			db.execute(f"DELETE FROM {store.DERIVED}")

		self.assertEqual(store.totals(*MARCH_2031, ("store/a",))[0], 0)

		store.ingest()

		self.assertEqual(store.totals(*MARCH_2031, ("store/a",))[0], 1)

	def test_ingest_cannot_see_a_backdated_row_but_rebuild_can(self):
		_log("store/a", "2031-03-10 09:00:00")
		store.rebuild()

		# Behind the high-water mark: the incremental path never looks this far back.
		_log("store/b", "2026-03-10 09:00:00")

		self.assertEqual(store.ingest(), 0)
		self.assertEqual(store.totals(*MARCH, ("store/b",))[0], 0)

		store.rebuild()

		self.assertEqual(store.totals(*MARCH, ("store/b",))[0], 1)

	def test_readers_in_parallel_threads_create_a_missing_file_once(self):
		errors = []
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "analytics.duckdb")
			start = threading.Barrier(8)

			def read():
				start.wait()
				try:
					with store.reader() as db:
						db.execute(f"SELECT COUNT(*) FROM {store.DERIVED}").fetchone()
				except Exception as e:
					errors.append(e)

			with patch.object(store, "database_path", return_value=path):
				threads = [threading.Thread(target=read) for _ in range(8)]
				for thread in threads:
					thread.start()
				for thread in threads:
					thread.join()

		self.assertEqual(errors, [])

	def test_a_reader_waits_for_a_writer_in_the_same_process(self):
		with store.writer() as held:
			self._assert_opens_once_released(store.reader, held)

	def test_a_writer_waits_for_a_reader_in_the_same_process(self):
		with store.reader() as held:
			self._assert_opens_once_released(store.writer, held)

	def test_a_reader_waits_for_a_file_already_attached_in_the_same_process(self):
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "analytics.duckdb")
			with patch.object(store, "database_path", return_value=path), duckdb.connect() as held:
				with store.writer():
					pass
				held.execute(f"ATTACH '{path}' AS held")
				self._assert_opens_once_released(store.reader, held)

	def _assert_opens_once_released(self, connection, held):
		with patch.object(store.time, "sleep", side_effect=lambda _: held.close()) as wait:
			with connection() as db:
				db.execute(f"SELECT COUNT(*) FROM {store.DERIVED}").fetchone()
		wait.assert_called_once()
