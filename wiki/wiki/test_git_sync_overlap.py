# Copyright (c) 2026, Frappe and Contributors
# See license.txt

import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from unittest.mock import patch

import frappe
from frappe.utils.background_jobs import execute_job

from wiki.tests import WikiTestCase
from wiki.wiki import git_sync
from wiki.wiki.git_sync import sync_space
from wiki.wiki.test_git_sync import _FakeRepo, _make_synced_space, _PNG_1x1

TIMEOUT = 30


class TestOverlappingGitSyncs(WikiTestCase):
	"""Each sync runs as a real job in its own thread, so it has its own database connection."""

	def setUp(self):
		super().setUp()
		self.space = _make_synced_space()
		self.commit()
		self.addCleanup(self.delete_space)

		self.repo = _FakeRepo({"intro.md": "# Intro\n![Logo](logo.png)", "logo.png": _PNG_1x1})
		self.repo.install(self)

		self.importing = threading.Event()
		self.finish_import = threading.Event()
		self.workers = ThreadPoolExecutor(max_workers=3)
		self.addCleanup(self.workers.shutdown)
		self.addCleanup(self.finish_import.set)

	def commit(self):
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def delete_space(self):
		frappe.db.rollback()
		frappe.delete_doc("Wiki Space", self.space.name)
		self.commit()

	def pause_image_import(self):
		"""Hold every image import until `finish_import`, like a slow GitHub download."""
		fetch_blob_bytes = git_sync._fetch_blob_bytes

		def fetch_when_allowed(*args, **kwargs):
			self.importing.set()
			self.finish_import.wait(TIMEOUT)
			return fetch_blob_bytes(*args, **kwargs)

		patcher = patch.object(git_sync, "_fetch_blob_bytes", fetch_when_allowed)
		patcher.start()
		self.addCleanup(patcher.stop)

	def start_job(self, trigger="Manual"):
		return self.workers.submit(
			execute_job,
			frappe.local.site,
			"wiki.wiki.git_sync.sync_space",
			None,
			"wiki_git_sync",
			{"space_name": self.space.name, "trigger": trigger},
			user="Administrator",
		)

	def start_job_and_pause_it(self):
		self.pause_image_import()
		job = self.start_job()
		self.assertTrue(self.importing.wait(TIMEOUT), "the sync never got to its images")
		frappe.db.rollback()
		return job

	def status(self):
		frappe.db.rollback()
		return frappe.db.get_value("Wiki Space", self.space.name, "last_sync_status")

	def logs(self):
		frappe.db.rollback()
		return frappe.get_all(
			"Wiki Git Sync Log",
			filters={"wiki_space": self.space.name},
			fields=["status", "commit_sha", "trigger"],
			order_by="creation asc",
		)

	def images(self):
		return frappe.get_all(
			"File",
			filters={"attached_to_name": self.space.name, "file_name": ["like", "gitimg-%"]},
			pluck="name",
		)

	def test_syncs_of_one_space_run_one_after_the_other(self):
		first = self.start_job_and_pause_it()
		self.repo.files["late.md"] = "# Late"
		self.repo.head_sha = "sha2"

		others = [self.start_job("Webhook"), self.start_job("Webhook")]
		stopped, waiting = wait(others, timeout=TIMEOUT, return_when=FIRST_COMPLETED)
		self.assertEqual(
			(len(stopped), len(waiting)), (1, 1), "one job waits and the other has nothing to do"
		)
		self.assertFalse(first.done())
		self.assertEqual([log.status for log in self.logs()], ["Running"])

		self.finish_import.set()
		for job in (first, *others):
			job.result(TIMEOUT)

		logs = self.logs()
		self.assertEqual(
			[(log.status, log.trigger) for log in logs], [("Success", "Manual"), ("Success", "Webhook")]
		)
		self.assertEqual(logs[-1].commit_sha, "sha2")
		self.assertEqual(self.status(), "Success")
		self.assertTrue(frappe.db.exists("Wiki Document", {"route": f"{self.space.route}/late"}))
		self.assertEqual(len(self.images()), 1)

	def test_a_job_that_waited_does_not_sync_the_same_commit_again(self):
		first = self.start_job_and_pause_it()
		second = self.start_job()
		self.assertEqual(wait([second], timeout=1).done, set())

		self.finish_import.set()
		first.result(TIMEOUT)
		second.result(TIMEOUT)

		self.assertEqual([log.status for log in self.logs()], ["Success", "No Change"])
		self.assertEqual(self.status(), "Success")
		self.assertEqual(len(self.images()), 1)

	def test_the_space_is_not_locked_while_images_are_imported(self):
		job = self.start_job_and_pause_it()
		self.assertEqual(self.status(), "Running")

		if frappe.db.db_type == "mariadb":
			frappe.db.sql("set session innodb_lock_wait_timeout = 1")
			self.addCleanup(frappe.db.sql, "set session innodb_lock_wait_timeout = default")
		with patch("frappe.enqueue"):
			frappe.get_doc("Wiki Space", self.space.name).sync_now()
		self.commit()
		self.assertEqual(self.status(), "Pending")

		self.finish_import.set()
		job.result(TIMEOUT)
		self.assertEqual(self.status(), "Success")

	def test_a_failed_sync_lets_the_next_one_run(self):
		with patch.object(git_sync, "_sync_to_live", side_effect=RuntimeError("boom")):
			self.start_job().result(TIMEOUT)
		self.assertEqual(self.status(), "Error")

		self.start_job().result(TIMEOUT)

		self.assertEqual(self.status(), "Success")
		self.assertEqual([log.status for log in self.logs()], ["Error", "Success"])
		self.assertEqual(len(self.images()), 1)

	def test_the_next_sync_closes_the_log_of_a_dead_worker(self):
		log_name = git_sync._start_sync_log(self.space.name)
		self.commit()

		self.start_job().result(TIMEOUT)

		self.assertEqual([log.status for log in self.logs()], ["Error", "Success"])
		log = frappe.get_doc("Wiki Git Sync Log", log_name)
		self.assertIn("stopped before it was done", log.error)
		self.assertIsNotNone(log.finished_at)

	def test_an_inline_sync_refuses_to_overlap_a_running_job(self):
		job = self.start_job_and_pause_it()

		with self.assertRaisesRegex(frappe.ValidationError, "already syncing"):
			sync_space(self.space.name)

		self.finish_import.set()
		job.result(TIMEOUT)

	def test_an_inline_sync_leaves_the_transaction_to_its_caller(self):
		sync_space(self.space.name)
		self.assertEqual(len(self.images()), 1)

		self.assertEqual(self.logs(), [])
		self.assertEqual(self.images(), [])

	def test_sync_now_queues_the_job_after_its_own_write_is_committed(self):
		with patch("frappe.enqueue") as enqueue:
			self.space.sync_now()

		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])
