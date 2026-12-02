"""Regression checks for the supported Python 3.9 installer runtime."""

import ast
import importlib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class Python39RuntimeTests(unittest.TestCase):
    def test_all_application_modules_parse_with_python39_grammar(self):
        for source in (ROOT / "auto_cpufreq").rglob("*.py"):
            with self.subTest(source=source.relative_to(ROOT)):
                ast.parse(
                    source.read_text(encoding="utf-8"),
                    filename=str(source),
                    feature_version=(3, 9),
                )

    def test_frontend_dataclass_modules_import(self):
        for name in ("process_health", "report_recommendations", "report_refresh"):
            with self.subTest(module=name):
                importlib.import_module("auto_cpufreq.modules." + name)


if __name__ == "__main__":
    unittest.main()
