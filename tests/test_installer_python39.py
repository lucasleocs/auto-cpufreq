"""Regression checks for the supported Python 3.9 installer runtime."""

import ast
import importlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import venv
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


class InstallerIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.directory = Path(cls.temp.name)
        cls.config = cls.directory / "pip.conf"
        cls.python = sys.executable
        if importlib.util.find_spec("pip") is None:
            venv.EnvBuilder(with_pip=True).create(cls.directory / "venv")
            cls.python = str(cls.directory / "venv/bin/python")
        source = (ROOT / "auto-cpufreq-installer").read_text()
        cls.functions = source[source.index("function verify_pip_destination {"):
                               source.index("function build_release_generation {")]

    def check_destination(self, config="", **env):
        self.config.write_text(config)
        return subprocess.run(
            ["bash", "-c", self.functions + '\nverify_pip_destination "$1"',
             "installer", self.python],
            env={**{key: value for key, value in os.environ.items()
                    if not key.startswith("PIP_")},
                 "PIP_CONFIG_FILE": str(self.config) if config else os.devnull, **env},
            capture_output=True, text=True,
        )

    def test_pip_destination_overrides_are_rejected(self):
        for option in ("target", "prefix", "root", "user", "install-option"):
            value = "true" if option == "user" else str(self.directory / "outside")
            with self.subTest(option=option):
                for result in (
                    self.check_destination(f"[global]\nquiet=3\n[install]\n{option}={value}\n"),
                    self.check_destination(**{"PIP_" + option.upper().replace("-", "_"): value}),
                ):
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("can install outside the virtual environment", result.stderr)

    def test_alternate_python_is_rejected_without_executing_it(self):
        alternate = self.directory / "alternate-python"
        marker = self.directory / "alternate-executed"
        alternate.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        alternate.chmod(0o755)
        for result in (
            self.check_destination(f"[global]\npython={alternate}\n"),
            self.check_destination(PIP_PYTHON=str(alternate)),
        ):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("can install outside the virtual environment", result.stderr)
        self.assertFalse(marker.exists())

    def test_network_configuration_and_disabled_user_install_are_allowed(self):
        result = self.check_destination(
            "[global]\nindex-url=https://example.invalid/simple\n"
            "proxy=http://example.invalid:8000\ncert=/tmp/custom-ca.pem\nuser=true\n"
            "[install]\nuser=false\n",
            PIP_USER="0",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_release_build_umask_is_public_and_restored_even_on_failure(self):
        command = """
umask 077
directory="$1"
python="$2"
build_release_generation() {
    "$python" -I -m venv --without-pip "$directory/public" || return 2
    mktemp -d "$directory/private.XXXXXXXX" || return 2
    return 1
}
build_release
[ "$?" = 1 ] && [ "$(umask)" = 0077 ]
"""
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                ["bash", "-c", self.functions + command, "installer", directory, self.python],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            root = Path(directory)
            self.assertEqual((root / "public").stat().st_mode & 0o777, 0o755)
            self.assertEqual((root / "public/bin").stat().st_mode & 0o777, 0o755)
            self.assertEqual((root / "public/pyvenv.cfg").stat().st_mode & 0o777, 0o644)
            self.assertEqual(next(root.glob("private.*")).stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
