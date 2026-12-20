# Copyright (c) 2026, Frappe and Contributors
# See license.txt

from pathlib import Path

import frappe
import tomllib
from semantic_version import SimpleSpec, Version

from wiki.tests import WikiTestCase as IntegrationTestCase


class TestFrappeRequirement(IntegrationTestCase):
	def test_v15_without_framework_ui_telemetry_is_rejected(self):
		pyproject = tomllib.loads(Path(frappe.get_app_path("wiki", "..", "pyproject.toml")).read_text())
		supported = SimpleSpec(pyproject["tool"]["bench"]["frappe-dependencies"]["frappe"])

		self.assertNotIn(Version("15.121.2"), supported)
		self.assertIn(Version("15.121.3"), supported)
		self.assertIn(Version("16.36.1"), supported)
		self.assertIn(Version("17.0.0-dev"), supported)
