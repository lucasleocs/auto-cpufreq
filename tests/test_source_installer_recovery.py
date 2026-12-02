"""Exercise the actual installer functions with temporary paths and fake init helpers."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


REPO = Path(__file__).resolve().parents[1]


class InstallerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.checkout = self.root / "checkout"
        shutil.copytree(REPO / "scripts", self.checkout / "scripts")
        shutil.copytree(REPO / "images", self.checkout / "images")
        self.install = self.root / "opt"
        self.release = self.install / "releases" / "0123456789ab.ABCDEFGH"
        self.share = self.root / "legacy"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "operations"
        self.wrapper = self.bin / "auto-cpufreq"
        self.stats = self.root / "stats"
        self.desktop = self.root / "applications" / "auto-cpufreq-gtk.desktop"

        functions = (REPO / "auto-cpufreq-installer").read_text().split(
            "function header {", 1
        )[1].rsplit("# root check", 1)[0]
        self.library = self.root / "functions.sh"
        self.library.write_text(
            "function header {" + functions.replace(
                "/usr/local/bin/cpufreqctl.auto-cpufreq", str(self.bin / "cpufreqctl.auto-cpufreq")
            ).replace(
                "/var/run/auto-cpufreq.stats", str(self.stats)
            ).replace(
                "/usr/bin/auto-cpufreq", str(self.bin / "native")
            )
        )

        # The test environment is not privileged; owner checks are emulated,
        # all paths remain private to the temporary directory.
        self.prefix = f"""
source '{self.library}'
SOURCE_ROOT='{self.checkout}'
INSTALL_ROOT='{self.install}'
RELEASES_PATH="$INSTALL_ROOT/releases"
CURRENT_PATH="$INSTALL_ROOT/current"
LEGACY_SHARE_DIR='{self.share}'
AUTO_CPUFREQ_FILE='{self.wrapper}'
AUTO_CPUFREQ_GTK_FILE="$AUTO_CPUFREQ_FILE-gtk"
AUTO_CPUFREQ_GTK_DESKTOP_FILE=auto-cpufreq-gtk.desktop
APPLICATIONS_PATH='{self.desktop.parent}'
IMG_FILE='{self.root / 'icon.png'}'
ORG_FILE='{self.root / 'org.auto-cpufreq.pkexec.policy'}'
package_owns_path() {{ [ "$1" = "${{NATIVE_OWNED:-}}" ]; }}
stat() {{
    if [ "$1" = -Lc ] && [ "$2" = '%u' ]; then
        echo 0
    else
        command stat "$@"
    fi
}}
update-desktop-database() {{ :; }}
"""
        self.fake_init = self.checkout / "scripts" / "auto-cpufreq-remove.sh"
        self.fake_init.write_text(
            f"""echo "service $*" >> '{self.log}'
if [ "$2" = --check ]; then exit "${{SERVICE_CHECK:-0}}"; fi
exit "${{SERVICE_REMOVE:-0}}"
"""
        )
        (self.checkout / "scripts" / "auto-cpufreq-power-state.sh").write_text(
            f"""echo "power $*" >> '{self.log}'
exit "${{POWER_RESTORE:-0}}"
"""
        )
        (self.checkout / "scripts" / "auto-cpufreq-venv-wrapper").write_text(
            f"#!/bin/sh\necho CLI_EXECUTED >> '{self.log}'\nexit 99\n"
        )

    def call(self, command, **env):
        return subprocess.run(
            ["bash", "-c", self.prefix + "\n" + command],
            cwd=self.checkout,
            capture_output=True,
            text=True,
            env={**os.environ, **env},
        )

    def prepare_broken_source(self):
        (self.release / "venv" / "bin").mkdir(parents=True)
        shutil.copytree(self.checkout / "scripts", self.release / "share" / "scripts")
        (self.install / "current").symlink_to("releases/" + self.release.name)
        shutil.copyfile(
            self.checkout / "scripts" / "auto-cpufreq-venv-wrapper", self.wrapper
        )
        self.wrapper.chmod(0o755)
        shutil.copyfile(self.fake_init, str(self.wrapper) + "-remove")
        self.stats.write_text("runtime")

    def test_offline_remove_even_when_python_missing(self):
        self.prepare_broken_source()
        result = self.call("tool_remove", SERVICE_CHECK="10")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.install.exists())
        self.assertFalse(self.wrapper.exists())
        self.assertFalse(self.stats.exists())
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["service --source --check", "service --source", "power restore"],
        )

    def test_remove_service_without_marker_or_source_root(self):
        result = self.call("tool_remove", SERVICE_CHECK="10")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["service --source --check", "service --source", "power restore"],
        )

    def test_failed_service_or_power_cleanup_preserves_source(self):
        self.prepare_broken_source()
        fail_service = self.call("tool_remove", SERVICE_CHECK="10", SERVICE_REMOVE="1")
        self.assertNotEqual(fail_service.returncode, 0)
        self.assertTrue(self.release.exists())
        self.assertTrue(self.wrapper.exists())
        self.assertNotIn("power", self.log.read_text())
        fail_power = self.call("tool_remove", SERVICE_CHECK="10", POWER_RESTORE="1")
        self.assertNotEqual(fail_power.returncode, 0)
        self.assertTrue(self.release.exists())
        self.assertTrue(Path(str(self.wrapper) + "-remove").exists())

    def test_native_package_ownership_wins_even_with_identical_file(self):
        self.prepare_broken_source()
        result = self.call("tool_remove", NATIVE_OWNED=str(self.wrapper))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("native package", result.stdout)
        self.assertTrue(self.wrapper.exists())
        self.assertFalse(self.log.exists())

    def test_external_current_link_is_preserved(self):
        self.install.mkdir()
        external = self.root / "external"
        external.mkdir()
        (self.install / "current").symlink_to(external)
        result = self.call("tool_remove")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.install / "current").resolve(), external)
        self.assertTrue(external.is_dir())
        self.assertFalse(self.log.exists())

    def test_dangling_managed_link_can_be_selected_during_rollback(self):
        self.release.parent.mkdir(parents=True)
        result = self.call('set_current_release "$RELEASES_PATH/0123456789ab.ABCDEFGH"')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.install / "current").is_symlink())
        self.assertFalse((self.install / "current").exists())
        self.assertEqual(self.call("validate_install_layout").returncode, 0)

    def test_unrecognized_source_root_is_preserved(self):
        self.install.mkdir()
        user_file = self.install / "important"
        user_file.write_text("user data")
        result = self.call("tool_remove")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(user_file.read_text(), "user data")

    def test_public_file_match_accepts_desktop_file_install_metadata(self):
        self.desktop.parent.mkdir()
        original = (self.checkout / "scripts" / self.desktop.name).read_text()
        self.desktop.write_text(original.rstrip("\n") + "\nX-Desktop-File-Install-Version=0.28\n")
        clean = self.call('validate_source_file "$APPLICATIONS_PATH/$AUTO_CPUFREQ_GTK_DESKTOP_FILE" "scripts/$AUTO_CPUFREQ_GTK_DESKTOP_FILE"')
        self.assertEqual(clean.returncode, 0, clean.stdout)
        self.desktop.write_text(original + "\nExec=/unmanaged\n")
        modified = self.call('validate_source_file "$APPLICATIONS_PATH/$AUTO_CPUFREQ_GTK_DESKTOP_FILE" "scripts/$AUTO_CPUFREQ_GTK_DESKTOP_FILE"')
        self.assertNotEqual(modified.returncode, 0)
        self.assertIn("unmanaged", modified.stdout)

    def test_unrecognized_update_parent_data_is_preserved(self):
        self.prepare_broken_source()
        data = self.install / "source" / "manual-checkout" / "my-changes"
        data.parent.mkdir(parents=True)
        data.write_text("keep this")
        result = self.call("tool_remove", SERVICE_CHECK="10")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(data.read_text(), "keep this")
        self.assertFalse(self.log.exists())

    def test_owned_source_live_and_manual_daemon_block_removal(self):
        self.prepare_broken_source()
        entrypoint = self.release / "venv" / "bin" / "auto-cpufreq"
        interpreter = entrypoint.with_name("python")
        # Invoke Python through the temporary source path, but run only a
        # sleeping process (never the real daemon). A fake argv[0] alone can
        # prevent a standalone Python 3.9 interpreter from locating its stdlib.
        interpreter.parent.mkdir(parents=True, exist_ok=True)
        interpreter.symlink_to(sys.executable)
        for mode in ("--live", "--daemon"):
            with self.subTest(mode=mode):
                proc = subprocess.Popen(
                    [str(interpreter), "-c", "import time; time.sleep(30)", str(entrypoint), mode],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                try:
                    for _ in range(100):
                        if str(interpreter).encode() in Path(f"/proc/{proc.pid}/cmdline").read_bytes().split(b"\0")[:1]:
                            break
                        time.sleep(0.01)
                    self.assertTrue(proc.poll() is None)
                    result = self.call("tool_remove")
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(mode, result.stdout)
                    self.assertTrue(self.release.exists())
                finally:
                    proc.terminate()
                    proc.wait(timeout=5)
                if self.log.exists():
                    self.assertNotIn("power", self.log.read_text())

    def test_rollback_keeps_broken_previous_link_and_candidate_on_restore_failure(self):
        self.prepare_broken_source()
        candidate = self.release.parent / "0123456789ab.IJKLMNOP"
        candidate.mkdir()
        result = self.call(
            f'PREPARED_RELEASE="{candidate}"; '
            'verify_release_runtime() { return 1; }; '
            'restore_public_files() { return 1; }; '
            'rollback_installation "$RELEASES_PATH/0123456789ab.ABCDEFGH"'
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Python runtime is unusable", result.stdout)
        self.assertIn("Candidate and remaining backups were kept", result.stdout)
        self.assertEqual((self.install / "current").resolve(), self.release)
        self.assertTrue(candidate.exists())

    def test_remove_is_idempotent(self):
        self.prepare_broken_source()
        self.assertEqual(self.call("tool_remove", SERVICE_CHECK="10").returncode, 0)
        self.assertEqual(self.call("tool_remove").returncode, 0)

    def test_install_rejects_unmarked_owned_service_before_package_manager(self):
        self.prepare_broken_source()
        Path(str(self.wrapper) + "-remove").unlink()
        result = self.call("tool_install", SERVICE_CHECK="10")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("daemon is still installed", result.stdout)
        self.assertTrue(self.wrapper.exists())


if __name__ == "__main__":
    unittest.main()
