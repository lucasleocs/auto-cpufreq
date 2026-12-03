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
        self.service_state = self.root / "service-state"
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
if [ "$2" = --check ]; then
    if [ "${{SERVICE_CHECK:-0}}" = 1 ]; then exit 1; fi
    if [ -f '{self.service_state}' ]; then
        [ "$(cat '{self.service_state}')" = absent ] && exit 0 || exit 10
    fi
    if [ "${{SERVICE_STATE:-absent}}" != absent ]; then exit 10; fi
    exit "${{SERVICE_CHECK:-0}}"
fi
if [ "$2" = --state ] || [ "$2" = --health ]; then
    if [ "${{SERVICE_CHECK:-0}}" = 1 ]; then exit 1; fi
    if [ -f '{self.service_state}' ]; then cat '{self.service_state}'; else printf '%s\n' "${{SERVICE_STATE:-absent}}"; fi
    exit 0
fi
if [ "${{SERVICE_REMOVE:-0}}" = 0 ]; then printf 'absent\n' > '{self.service_state}'; fi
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

    def mock_build(self):
        # Exercise real transaction/ownership/link/publication logic while
        # replacing only operations that need root, distro packages or a venv.
        return f"""
prepare_source_release() {{
    echo build >> '{self.log}'
    [ "${{BUILD_FAIL:-0}}" = 0 ] || return 1
    ensure_install_layout || return 1
    PREPARED_RELEASE=$(mktemp -d "$RELEASES_PATH/abcdef012345.XXXXXXXX") || return 1
    mkdir -p "$PREPARED_RELEASE/venv/bin" "$PREPARED_RELEASE/share"
    cp -r "$SOURCE_ROOT/scripts" "$SOURCE_ROOT/images" "$PREPARED_RELEASE/share/"
    printf '3.2.0\n' > "$PREPARED_RELEASE/version"
    printf 'abcdef012345%028d\n' 0 > "$PREPARED_RELEASE/revision"
    printf 'v3.2.0\n' > "$PREPARED_RELEASE/release-tag"
    for exe in python auto-cpufreq auto-cpufreq-gtk; do
        printf '#!/bin/sh\necho 3.2.0\n' > "$PREPARED_RELEASE/venv/bin/$exe"
        chmod 755 "$PREPARED_RELEASE/venv/bin/$exe"
    done
    touch "$PREPARED_RELEASE/.complete"
}}
verify_release_runtime() {{
    [ "$1" != '{self.release}/venv' ] || [ "${{OLD_HEALTHY:-0}}" = 1 ]
}}
verify_command_version() {{ return "${{VERIFY_FAIL:-0}}"; }}
# The service-state unit tests exercise this boundary with a fake systemd.
deploy_daemon_state() {{
    [ "$1" != absent ] || return 0
    echo "deploy $*" >> '{self.log}'
    case "$*" in
        *'{self.release}'*) [ "${{ROLLBACK_DEPLOY_FAIL:-0}}" = 0 ] || return 1;;
        *) [ "${{DEPLOY_FAIL:-0}}" = 0 ] || return 1;;
    esac
    printf '%s\n' "$1" > '{self.service_state}'
    return 0
}}
"""

    def install_with_mock_build(self, **env):
        return self.call(self.mock_build() + "\ntool_install", **env)

    def test_install_rejects_unmanaged_service_before_package_manager(self):
        self.prepare_broken_source()
        Path(str(self.wrapper) + "-remove").unlink()
        result = self.install_with_mock_build(SERVICE_CHECK="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("build", self.log.read_text())
        self.assertTrue(self.wrapper.exists())

    def test_candidate_failure_never_stops_the_previous_daemon(self):
        self.prepare_broken_source()
        result = self.install_with_mock_build(SERVICE_STATE="enabled-active", BUILD_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.install / "current").resolve(), self.release)
        operations = self.log.read_text().splitlines()
        self.assertIn("build", operations)
        self.assertNotIn("service --source", operations)

    def test_broken_source_daemon_is_migrated_without_old_python(self):
        self.prepare_broken_source()
        override = self.install / "override.pickle"
        override.write_bytes(b"override")
        result = self.install_with_mock_build(SERVICE_STATE="enabled-active")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual((self.install / "current").resolve(), self.release)
        self.assertTrue(self.release.exists())
        self.assertEqual((self.install / "previous").resolve(), self.release)
        self.assertEqual(override.read_bytes(), b"override")
        self.assertEqual(self.stats.read_text(), "runtime")
        self.assertFalse((self.install / ".daemon-intent").exists())
        operations = self.log.read_text().splitlines()
        self.assertLess(operations.index("build"), operations.index("service --source"))
        self.assertTrue(any(op.startswith("deploy ") and "enabled-active" in op for op in operations))
        self.assertNotIn("CLI_EXECUTED", operations)

    def test_removed_daemon_remains_removed_after_replacement(self):
        self.prepare_broken_source()
        Path(str(self.wrapper) + "-remove").unlink()
        result = self.install_with_mock_build(SERVICE_STATE="absent")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("deploy ", self.log.read_text())
        self.assertFalse((self.install / ".daemon-intent").exists())

    def test_interrupted_deployment_can_be_retried(self):
        self.prepare_broken_source()
        (self.install / ".daemon-intent").write_text("enabled-active\n")
        (self.install / ".daemon-intent").chmod(0o600)
        result = self.install_with_mock_build(SERVICE_STATE="absent")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(any(op.startswith("deploy ") and "enabled-active" in op
                            for op in self.log.read_text().splitlines()))
        self.assertFalse((self.install / ".daemon-intent").exists())

    def test_explicit_removal_intent_prevents_resurrection(self):
        self.prepare_broken_source()
        (self.install / ".daemon-intent").write_text("absent\n")
        (self.install / ".daemon-intent").chmod(0o600)
        result = self.install_with_mock_build(SERVICE_STATE="enabled-active")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("deploy ", self.log.read_text())
        self.assertFalse((self.install / ".daemon-intent").exists())


    def test_failed_daemon_deployment_keeps_useful_cli_and_retry_intent(self):
        self.prepare_broken_source()
        failed = self.install_with_mock_build(SERVICE_STATE="enabled-active", DEPLOY_FAIL="1")
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertNotEqual((self.install / "current").resolve(), self.release)
        self.assertEqual((self.install / ".daemon-intent").read_text(), "enabled-active\n")
        self.assertTrue((self.install / "source-update.py").is_file())
        retry = self.install_with_mock_build()
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertFalse((self.install / ".daemon-intent").exists())
        self.assertEqual(self.service_state.read_text().strip(), "enabled-active")

    def test_legacy_venv_and_failed_daemon_are_replaced_without_uninstall(self):
        self.prepare_broken_source()
        (self.install / "current").unlink()
        (self.release / "venv").rename(self.install / "venv")
        (self.release / "share").rename(self.share)
        self.release.rmdir()
        result = self.install_with_mock_build(SERVICE_STATE="enabled-active")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.install / "venv").exists())
        self.assertTrue((self.install / "current").is_dir())
        self.assertEqual(self.service_state.read_text().strip(), "enabled-active")
        self.assertNotIn("CLI_EXECUTED", self.log.read_text())

    def test_failed_stop_keeps_old_current_and_intent(self):
        self.prepare_broken_source()
        result = self.install_with_mock_build(SERVICE_STATE="enabled-active", SERVICE_REMOVE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.install / "current").resolve(), self.release)
        self.assertEqual((self.install / ".daemon-intent").read_text(), "enabled-active\n")
        self.assertNotIn("deploy ", self.log.read_text())

    def test_failed_deploy_restores_usable_previous_release(self):
        self.prepare_broken_source()
        for executable in ("python", "auto-cpufreq", "auto-cpufreq-gtk"):
            path = self.release / "venv" / "bin" / executable
            path.write_text("#!/bin/sh\necho 3.2.0\n")
            path.chmod(0o755)
        result = self.install_with_mock_build(SERVICE_STATE="enabled-active", OLD_HEALTHY="1", DEPLOY_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.install / "current").resolve(), self.release)
        self.assertEqual(self.service_state.read_text().strip(), "enabled-active")
        self.assertFalse((self.install / ".daemon-intent").exists())
        self.assertIn("previous usable release", result.stdout)

    def test_failed_cli_publication_checks_old_runtime_once_before_rollback(self):
        self.prepare_broken_source()
        for executable in ("python", "auto-cpufreq", "auto-cpufreq-gtk"):
            path = self.release / "venv" / "bin" / executable
            path.write_text("#!/bin/sh\necho 3.2.0\n")
            path.chmod(0o755)
        result = self.call(self.mock_build() + f"""
verify_command_version() {{
    [ "$1" != "$AUTO_CPUFREQ_FILE" ] || return 1
    if [ "$1" = '{self.release}/venv/bin/auto-cpufreq' ]; then
        echo old-cli-check >> '{self.log}'
    fi
}}
tool_install
""", SERVICE_STATE="enabled-active", OLD_HEALTHY="1")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.install / "current").resolve(), self.release)
        self.assertEqual(self.service_state.read_text().strip(), "enabled-active")
        self.assertFalse((self.install / ".daemon-intent").exists())
        self.assertEqual(self.log.read_text().splitlines().count("old-cli-check"), 1)

    def test_candidate_metadata_requires_requested_exact_release_tag(self):
        self.release.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.checkout)], check=True)
        subprocess.run(["git", "-C", str(self.checkout), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "test release"], check=True)
        subprocess.run(["git", "-C", str(self.checkout), "tag", "v3.2.0"], check=True)
        cmd = f'record_release_version "{self.release}" "3.2.0+0123456"'
        rejected = self.call(cmd, AUTO_CPUFREQ_UPDATE_VERSION="3.3.0")
        self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
        self.assertFalse((self.release / "version").exists())
        accepted = self.call(cmd, AUTO_CPUFREQ_UPDATE_VERSION="3.2.0")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertEqual((self.release / "version").read_text(), "3.2.0\n")
        self.assertEqual((self.release / "release-tag").read_text(), "v3.2.0\n")

    def test_only_current_and_previous_complete_generations_remain(self):
        self.prepare_broken_source()
        Path(str(self.wrapper) + "-remove").unlink()
        for _ in range(3):
            result = self.install_with_mock_build()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        active = (self.install / "current").resolve()
        previous = (self.install / "previous").resolve()
        self.assertNotEqual(active, previous)
        complete = {path for path in (self.install / "releases").iterdir()
                    if (path / ".complete").exists()}
        self.assertEqual(complete, {active, previous})


if __name__ == "__main__":
    unittest.main()
