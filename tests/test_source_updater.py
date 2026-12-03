"""Source update recovery tests without modifying the host installation."""

import ast
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, run
from types import SimpleNamespace
from unittest.mock import Mock, patch


PROJECT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("source_updater", PROJECT / "scripts/auto-cpufreq-source-update.py")
UPDATER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(UPDATER)


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.install = self.root / "opt"
        self.bin = self.root / "bin"
        self.command = self.bin / "auto-cpufreq"
        self.icon = self.root / "auto-cpufreq.png"
        self.policy = self.root / "org.auto-cpufreq.pkexec.policy"
        self.lock = self.root / "lock"
        self.release = self.install / "releases/123456789abc.abcdefgh"
        self.scripts = self.release / "share/scripts"
        self.scripts.mkdir(parents=True)
        self.bin.mkdir()
        self.command.write_text("#!/bin/sh\necho 'auto-cpufreq version: 3.2.0 (git: 1234567)'\n")
        self.command.chmod(0o755)
        (self.scripts / "auto-cpufreq-venv-wrapper").write_bytes(self.command.read_bytes())
        (self.release / "share/images").mkdir()
        self.public_files = {
            self.bin / "auto-cpufreq-gtk": (self.scripts / "start_app", b"#!/bin/sh\nexit 0\n", 0o755),
            self.icon: (self.release / "share/images/icon.png", b"icon", 0o644),
            self.policy: (self.scripts / self.policy.name, b"policy", 0o644),
        }
        for path, (template, content, mode) in self.public_files.items():
            template.write_bytes(content)
            path.write_bytes(content)
            path.chmod(mode)
        (self.scripts / "style.css").write_text("/* test stylesheet */\n")
        (self.scripts / "style.css").chmod(0o644)
        (self.release / "version").write_text("3.2.0\n")
        (self.release / "release-tag").write_text("v3.2.0\n")
        (self.release / ".complete").touch()
        (self.install / "current").symlink_to(self.release)
        (self.scripts / "auto-cpufreq-remove.sh").write_text("echo absent\n")
        self.patch(UPDATER, ROOT=self.install, COMMAND=self.command, ICON=self.icon, POLICY=self.policy,
                   LOCK_DIR=self.lock, gtk_runtime_healthy=lambda _: True)
        self.patch(os, geteuid=lambda: 0)
        original_lstat = Path.lstat
        def lstat(path, *args, **kwargs):
            result = original_lstat(path, *args, **kwargs)
            if path.is_relative_to(self.root) or path in self.root.parents:
                # The test suite may run without root. Simulate root ownership
                # but retain real file types, modes, device and inode.
                fields = list(result)
                fields[4] = 0
                return os.stat_result(fields)
            return result
        self.patch(Path, lstat=lstat)

    def patch(self, obj, **attributes):
        for name, value in attributes.items():
            mock = patch.object(obj, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def deploy_daemon(self, state, *, power=True):
        (self.scripts / "auto-cpufreq-remove.sh").write_text(f"echo {state}\n")
        (self.scripts / "auto-cpufreq-install.sh").write_text("#!/bin/sh\nexit 0\n")
        (self.scripts / "cpufreqctl.sh").write_text("#!/bin/sh\nexit 0\n")
        helpers = {
            self.bin / "auto-cpufreq-remove": self.scripts / "auto-cpufreq-remove.sh",
            self.bin / "auto-cpufreq-install": self.scripts / "auto-cpufreq-install.sh",
            self.bin / "cpufreqctl.auto-cpufreq": self.scripts / "cpufreqctl.sh",
        }
        for path, template in helpers.items():
            path.write_bytes(template.read_bytes())
            path.chmod(0o755)
        if power:
            (self.install / ".power-state").mkdir(mode=0o700)
        return helpers

    def test_current_healthy_release_does_not_prompt(self):
        self.patch(UPDATER, latest_release=lambda: "v3.2.0")
        with patch("builtins.input", side_effect=AssertionError("healthy releases must not prompt")):
            self.assertEqual(UPDATER.main(["--update"]), 0)

    def test_broken_runtime_reinstalls_same_release(self):
        self.command.write_text("#!/bin/sh\nexit 1\n")
        installer = Mock()
        self.patch(UPDATER, latest_release=lambda: "v3.2.0", install_release=installer)
        with patch("builtins.input", return_value="yes"):
            self.assertEqual(UPDATER.main(["--update", str(self.root)]), 0)
        self.assertEqual(installer.call_args.args[:2], ("v3.2.0", str(self.root)))

    def test_gtk_only_failure_reinstalls_same_release(self):
        self.patch(UPDATER, latest_release=lambda: "v3.2.0", gtk_runtime_healthy=lambda _: False)
        self.assertEqual(UPDATER.select_release(), ("v3.2.0", (3, 2, 0)))

    def test_pending_daemon_reinstalls_same_release_and_gui_can_check(self):
        (self.install / ".daemon-intent").write_text("enabled-active\n")
        self.patch(os, geteuid=lambda: 1000)
        self.patch(UPDATER, latest_release=lambda: "v3.2.0")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(UPDATER.main(["--check"]), 0)
            self.assertEqual(out.getvalue(), "v3.2.0\n")

    def test_failed_daemon_forces_same_version_repair(self):
        self.deploy_daemon("enabled-active")
        (self.scripts / "auto-cpufreq-remove.sh").write_text("exit 1\n")
        (self.bin / "auto-cpufreq-remove").write_text("exit 1\n")
        self.patch(UPDATER, latest_release=lambda: "v3.2.0")
        self.assertEqual(UPDATER.select_release(), ("v3.2.0", (3, 2, 0)))

    def test_disabled_inactive_legacy_daemon_without_journal_is_healthy(self):
        self.deploy_daemon("disabled-inactive", power=False)
        self.assertTrue(UPDATER.healthy(self.release, (3, 2, 0)))

    def test_missing_metadata_repairs_without_downgrade(self):
        for name, value in (("version", "3.2.0\n"), (".complete", "")):
            with self.subTest(name=name):
                path = self.release / name
                path.unlink()
                with patch.object(UPDATER, "latest_release", return_value="v3.2.0"):
                    self.assertEqual(UPDATER.select_release(), ("v3.2.0", (3, 2, 0)))
                with patch.object(UPDATER, "latest_release", return_value="v3.1.0"):
                    with self.assertRaisesRegex(ValueError, "downgrade"):
                        UPDATER.select_release()
                path.write_text(value)

    def test_conflicting_or_unsafe_metadata_is_not_used_to_repair(self):
        version = self.release / "version"
        tag = self.release / "release-tag"
        version.write_text("3.3.0\n")
        with self.assertRaisesRegex(ValueError, "does not match"):
            UPDATER.installed_version(self.release)
        version.write_text("3.2.0\n")
        tag.unlink()
        (self.install / ".daemon-intent").write_text("enabled-active\n")
        with self.assertRaisesRegex(ValueError, "tag is missing"):
            UPDATER.installed_version(self.release)
        tag.symlink_to(version)
        with self.assertRaises(PermissionError):
            UPDATER.installed_version(self.release)

    def test_interrupted_legacy_migration_uses_verified_candidate(self):
        legacy = self.install / "releases/abcdef012345.abcdefgh"
        legacy.mkdir()
        (legacy / ".complete").touch()
        (self.install / "current").unlink()
        (self.install / "current").symlink_to(legacy)
        (self.install / ".daemon-intent").write_text("enabled-active\n")
        self.patch(UPDATER, latest_release=lambda: "v3.2.0")
        self.assertEqual(UPDATER.select_release(), ("v3.2.0", (3, 2, 0)))

    def test_missing_current_does_not_ignore_development_or_newer_metadata(self):
        (self.install / "current").unlink()
        other = self.install / "releases/abcdef012345.abcdefgh"
        other.mkdir()
        (other / "version").write_text("3.3.0\n")
        (other / "release-tag").write_text("v3.3.0\n")
        self.patch(UPDATER, latest_release=lambda: "v3.2.0")
        with self.assertRaisesRegex(ValueError, "downgrade"):
            UPDATER.select_release()
        (other / "release-tag").unlink()
        with self.assertRaisesRegex(ValueError, "downgrade"):
            UPDATER.select_release()
        (other / "release-tag").write_text("")
        with self.assertRaisesRegex(ValueError, "Development checkouts"):
            UPDATER.select_release()

    def test_public_files_and_daemon_helpers_must_match(self):
        helpers = self.deploy_daemon("enabled-active")
        files = [*self.public_files, *helpers, self.command]
        self.assertTrue(UPDATER.healthy(self.release, (3, 2, 0)))
        for path in files:
            content = path.read_bytes()
            mode = path.stat().st_mode & 0o777
            with self.subTest(path=path.name):
                path.unlink()
                self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))
                path.write_bytes(b"unexpected file")
                path.chmod(mode)
                self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))
                path.write_bytes(content)
                path.chmod(0o600)
                self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))
                path.chmod(mode)
        self.assertTrue(UPDATER.healthy(self.release, (3, 2, 0)))

    def test_unrecognized_wrapper_is_not_executed(self):
        self.command.write_text("unexpected wrapper\n")
        with patch.object(UPDATER, "command_version", side_effect=AssertionError("unsafe wrapper executed")):
            self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))

    def test_absent_daemon_allows_debug_helper_but_not_orphan_install_marker(self):
        (self.scripts / "cpufreqctl.sh").write_text("#!/bin/sh\nexit 0\n")
        helper = self.bin / "cpufreqctl.auto-cpufreq"
        helper.write_bytes((self.scripts / "cpufreqctl.sh").read_bytes())
        helper.chmod(0o755)
        self.assertTrue(UPDATER.healthy(self.release, (3, 2, 0)))
        (self.bin / "auto-cpufreq-install").touch()
        self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))

    def test_unprivileged_check_validates_files_and_observes_systemd_state(self):
        self.deploy_daemon("enabled-active")
        self.patch(os, geteuid=lambda: 1000)
        original_is_dir = Path.is_dir
        with patch.object(Path, "is_dir", lambda path: path == Path("/run/systemd/system") or original_is_dir(path)), \
             patch.object(UPDATER, "command_version", return_value=(3, 2, 0)), \
             patch.object(UPDATER, "run", return_value=CompletedProcess([], 0, "LoadState=loaded\nActiveState=active\nSubState=running\n")) as runner:
            self.assertTrue(UPDATER.healthy(self.release, (3, 2, 0)))
            self.assertEqual(runner.call_args.args[0][0], "systemctl")
            runner.return_value = CompletedProcess([], 0, "LoadState=loaded\nActiveState=activating\nSubState=auto-restart\n")
            self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))
            (self.bin / "auto-cpufreq-install").unlink()
            runner.reset_mock()
            self.assertFalse(UPDATER.healthy(self.release, (3, 2, 0)))
            runner.assert_not_called()
            (self.bin / "auto-cpufreq-remove").unlink()
            (self.bin / "cpufreqctl.auto-cpufreq").unlink()
            (self.install / ".power-state").rmdir()
            runner.return_value = CompletedProcess([], 1, "LoadState=not-found\nActiveState=inactive\nSubState=dead\n")
            self.assertTrue(UPDATER.healthy(self.release, (3, 2, 0)))

    def test_no_downgrade_and_development_checkout_guard(self):
        self.patch(UPDATER, latest_release=lambda: "v3.1.0")
        self.assertEqual(UPDATER.select_release(), (None, (3, 2, 0)))
        self.command.unlink()
        with self.assertRaisesRegex(ValueError, "downgrade"):
            UPDATER.select_release()
        (self.release / "release-tag").write_text("")
        with self.assertRaisesRegex(ValueError, "Development checkouts"):
            UPDATER.select_release()

    def test_missing_active_generation_recovers_using_stable_metadata(self):
        (self.install / "current").unlink()
        self.patch(UPDATER, latest_release=lambda: "v3.2.0")
        self.assertEqual(UPDATER.select_release(), ("v3.2.0", (3, 2, 0)))

    def test_lock_conflict_does_not_download_or_prompt(self):
        self.lock.mkdir()
        fd = os.open(self.lock, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        flock(fd, LOCK_EX | LOCK_NB)
        with patch.object(UPDATER, "latest_release", side_effect=AssertionError("must acquire lock first")):
            self.assertEqual(UPDATER.main(["--update"]), 1)

    def test_updater_lock_allows_child_but_excludes_independent_installer(self):
        with UPDATER.operation_lock() as fd:
            child = run(["bash", "-c", f"flock -n {fd}"], pass_fds=(fd,))
            self.assertEqual(child.returncode, 0)
            independent = run(["flock", "-n", str(self.lock), "true"])
            self.assertNotEqual(independent.returncode, 0)
        self.assertEqual(run(["flock", "-n", str(self.lock), "true"]).returncode, 0)

    def test_staging_parent_rejects_writable_ancestor_and_symlink(self):
        parent = self.root / "unsafe"
        parent.mkdir()
        parent.chmod(0o777)
        with self.assertRaises(PermissionError):
            UPDATER.staging_parent(str(parent / "subdir"))
        link = self.root / "link"
        link.symlink_to(self.install)
        with self.assertRaises(PermissionError):
            UPDATER.staging_parent(str(link / "subdir"))

    def test_failed_fetch_cleans_staging_without_invoking_installer(self):
        parent = self.install / "source"
        def fake_run(command, **kwargs):
            if "fetch" in command:
                raise CalledProcessError(1, command)
            return CompletedProcess(command, 0)
        runner = Mock(side_effect=fake_run)
        with patch.object(UPDATER, "run", runner):
            with self.assertRaises(CalledProcessError):
                UPDATER.install_release("v3.2.1", str(parent), 8)
        self.assertEqual([c.args[0][1] for c in runner.call_args_list], ["init", "fetch"])
        self.assertEqual(list(parent.iterdir()), [])

    def test_older_download_rejected_before_installer_can_change_daemon(self):
        parent = self.install / "source"
        def fake_run(command, **kwargs):
            if "checkout" in command:
                (kwargs["cwd"] / "auto-cpufreq-installer").write_text("# auto-cpufreq-update-lock-v1\n")
            return CompletedProcess(command, 0)
        runner = Mock(side_effect=fake_run)
        with patch.object(UPDATER, "run", runner):
            with self.assertRaisesRegex(ValueError, "source update protocol"):
                UPDATER.install_release("v3.2.1", str(parent), 8)
        self.assertEqual([c.args[0][1] for c in runner.call_args_list], ["init", "fetch", "checkout"])
        self.assertEqual(list(parent.iterdir()), [])

    def test_fetch_exact_tag_and_pass_expected_version_and_lock(self):
        parent = self.install / "source"
        def fake_run(command, **kwargs):
            if "checkout" in command:
                (kwargs["cwd"] / "auto-cpufreq-installer").write_text(
                    "# auto-cpufreq-update-lock-v1\n# auto-cpufreq-update-version-v1\n")
            return CompletedProcess(command, 0)
        runner = Mock(side_effect=fake_run)
        with patch.object(UPDATER, "run", runner), patch.object(UPDATER, "healthy", return_value=True):
            UPDATER.install_release("v3.2.0", str(parent), 8)
        calls = runner.call_args_list
        self.assertIn("refs/tags/v3.2.0:refs/tags/v3.2.0", calls[1].args[0])
        self.assertIn("refs/tags/v3.2.0^{commit}", calls[2].args[0])
        self.assertEqual(calls[-1].kwargs["env"]["AUTO_CPUFREQ_UPDATE_VERSION"], "3.2.0")
        self.assertEqual(calls[-1].kwargs["env"]["AUTO_CPUFREQ_LOCK_FD"], "8")
        self.assertEqual(calls[-1].kwargs["pass_fds"], (8,))
        self.assertEqual(list(parent.iterdir()), [])


class WrapperTests(unittest.TestCase):
    def test_update_dispatches_before_current_or_venv_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "opt"
            root.mkdir()
            updater = root / "source-update.py"
            updater.write_text("import sys; print(repr(sys.argv[1:]))\n")
            wrapper = Path(directory) / "wrapper"
            source = (PROJECT / "scripts/auto-cpufreq-venv-wrapper").read_text()
            source = source.replace("/opt/auto-cpufreq", str(root))
            # Simulate root ownership when running as an unprivileged tester,
            # retaining the actual mode checks.
            source = source.replace('stat -c \'%u\' "$path"', 'printf 0')
            wrapper.write_text(source)
            for args in (["--update"], ["--update=/tmp"], ["--update", "/tmp"]):
                with self.subTest(args=args):
                    result = run(["bash", str(wrapper), *args], text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), repr(args))
            updater.chmod(0o666)
            result = run(["bash", str(wrapper), "--update"], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("permissions", result.stderr)


class GuiUpdateTests(unittest.TestCase):
    def test_gui_confirms_update_using_stable_source_wrapper(self):
        tree = ast.parse((PROJECT / "auto_cpufreq/gui/app.py").read_text())
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "_run_update")
        tree.body = [method]
        runner = Mock(return_value=CompletedProcess([], 0))
        idle_add = Mock()
        namespace = {"run": runner, "PIPE": -1,
                     "GLib": SimpleNamespace(idle_add=idle_add),
                     "is_source_installation": lambda: True}
        exec(compile(tree, "app.py", "exec"), namespace)
        self_obj = SimpleNamespace(destroyed=False, _finish_update=Mock())
        namespace["_run_update"](self_obj)
        runner.assert_called_once_with(
            ["pkexec", "/usr/local/bin/auto-cpufreq", "--update"],
            input="y\n", text=True, stderr=-1,
        )
        idle_add.assert_called_once()


if __name__ == "__main__":
    unittest.main()
