"""Source deployment/update regressions without hardware, services or host writes."""
import ast
import os
import shutil
import stat
import tempfile
import unittest
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from unittest.mock import Mock, patch


CORE = Path(__file__).resolve().parents[1] / "auto_cpufreq/core.py"
FUNCTIONS = {
    "_change_source_daemon", "_source_daemon_operation",
    "is_source_installation",
    "acquire_source_operation_lock",
}


def core_functions(**namespace):
    tree = ast.parse(CORE.read_text())
    tree.body = [node for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
    exec(compile(tree, str(CORE), "exec"), namespace)
    return namespace


def root_owned(result):
    values = list(result)
    values[4] = 0
    return os.stat_result(values)


class SourceDaemonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install_root = self.root / "opt"
        self.lock = self.root / "lock"
        self.public = self.root / "bin"
        self.scripts = self.root / "scripts"
        for p in (self.install_root, self.public, self.scripts):
            p.mkdir()
        self.helpers = (
            "auto-cpufreq-remove", "auto-cpufreq-install", "cpufreqctl.auto-cpufreq",
        )
        for helper, template in zip(
                self.helpers, ("auto-cpufreq-remove.sh", "auto-cpufreq-install.sh", "cpufreqctl.sh")):
            (self.scripts / template).write_text(helper)
        self.stats = self.install_root / "stats"
        self.override = self.install_root / "override.pickle"
        self.turbo_override = self.install_root / "turbo-override.pickle"
        self.state = self.install_root / ".power-state"
        self.intent = self.install_root / ".daemon-intent"
        self.calls = []
        self.failures = {}
        self.change = core_functions(
            Path=self.mapped_path, os=os,
            mkstemp=tempfile.mkstemp,
            S_ISDIR=stat.S_ISDIR, S_ISREG=stat.S_ISREG,
            flock=flock, LOCK_EX=LOCK_EX, LOCK_NB=LOCK_NB,
            SCRIPTS_DIR=self.scripts, SOURCE_INSTALL_ROOT=self.install_root,
            auto_cpufreq_stats_path=self.stats,
            governor_override_state=self.override,
            turbo_override_state=self.turbo_override,
            tlp_service_detect=lambda: None,
            source_live_is_running=lambda: False,
            _source_script=self.source_script,
        )
        real_stat = Path.stat
        real_lstat = Path.lstat
        real_fstat = os.fstat
        for mock in (
            patch.object(Path, "stat", lambda p, *args, **kwargs: root_owned(
                real_stat(p, *args, **kwargs)) if p.is_relative_to(self.root)
                else real_stat(p, *args, **kwargs)),
            patch.object(Path, "lstat", lambda p, *args, **kwargs: root_owned(
                real_lstat(p, *args, **kwargs)) if p.is_relative_to(self.root)
                else real_lstat(p, *args, **kwargs)),
            patch.object(os, "fstat", lambda fd: root_owned(real_fstat(fd))),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def mapped_path(self, path):
        if str(path).startswith("/usr/local/bin/"):
            return self.public / Path(path).name
        if str(path) == "/run/auto-cpufreq":
            return self.lock
        p = Path(path)
        if not p.is_relative_to(self.root):
            raise AssertionError("unmapped path: " + str(path))
        return p

    def source_script(self, name, *args):
        command = (name, *args)
        self.calls.append(command)
        status = self.failures.get(command, 0)
        if name == "auto-cpufreq-power-state.sh" and args == ("disable",):
            self.state.mkdir(exist_ok=True)
        elif name == "auto-cpufreq-power-state.sh" and args == ("restore",) and not status:
            if self.state.exists():
                self.state.rmdir()
        return status

    def assert_helpers(self, present):
        for name in self.helpers:
            self.assertEqual((self.public / name).exists(), present, name)

    def test_install_then_remove_orders_power_and_service_changes(self):
        self.assertEqual(self.change["_change_source_daemon"](True), 0)
        self.assert_helpers(True)
        self.assertEqual(self.calls[-2:], [
            ("auto-cpufreq-power-state.sh", "disable"),
            ("auto-cpufreq-install.sh", "--source"),
        ])
        self.override.write_text("override")
        self.stats.write_text("stats")
        self.assertEqual(self.change["_change_source_daemon"](False), 0)
        self.assertEqual(self.calls[-2:], [
            ("auto-cpufreq-remove.sh", "--source"),
            ("auto-cpufreq-power-state.sh", "restore"),
        ])
        self.assert_helpers(False)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.stats.exists())
        self.assertFalse(self.override.exists())

    def test_deploy_failure_rolls_back_and_stop_failure_preserves_state(self):
        for stop_fails in (False, True):
            with self.subTest(stop_fails=stop_fails):
                self.calls.clear()
                self.failures[
                    ("auto-cpufreq-install.sh", "--source")] = 1
                self.failures[
                    ("auto-cpufreq-remove.sh", "--source")] = int(stop_fails)
                self.assertNotEqual(self.change["_change_source_daemon"](True), 0)
                self.assert_helpers(stop_fails)
                self.assertEqual(self.state.exists(), stop_fails)
                self.assertIn(("auto-cpufreq-remove.sh", "--source"), self.calls)
                self.assertEqual(
                    ("auto-cpufreq-power-state.sh", "restore") in self.calls,
                    not stop_fails,
                )

    def test_failed_deploy_preserves_previous_runtime_files(self):
        self.override.write_text("previous override")
        self.stats.write_text("previous stats")
        existing_helper = self.public / "cpufreqctl.auto-cpufreq"
        existing_helper.write_text(existing_helper.name)
        existing_helper.chmod(0o640)
        source_script = self.source_script

        def fail_after_start(name, *args):
            if (name, *args) == ("auto-cpufreq-install.sh", "--source"):
                self.stats.write_text("failed daemon output")
                return 1
            return source_script(name, *args)

        self.change["_source_script"] = fail_after_start
        self.assertEqual(self.change["_change_source_daemon"](True), 1)
        self.assertEqual(self.override.read_text(), "previous override")
        self.assertEqual(self.stats.read_text(), "previous stats")
        self.assertEqual(existing_helper.read_text(), existing_helper.name)
        self.assertEqual(stat.S_IMODE(existing_helper.stat().st_mode), 0o640)
        self.assertFalse((self.public / "auto-cpufreq-install").exists())
        self.assertFalse((self.public / "auto-cpufreq-remove").exists())
        self.assertFalse(self.state.exists())

    def test_failed_deploy_does_not_leave_new_stats(self):
        source_script = self.source_script

        def fail_after_start(name, *args):
            if (name, *args) == ("auto-cpufreq-install.sh", "--source"):
                self.stats.write_text("failed daemon output")
                return 1
            return source_script(name, *args)

        self.change["_source_script"] = fail_after_start
        self.assertEqual(self.change["_change_source_daemon"](True), 1)
        self.assert_helpers(False)
        self.assertFalse(self.stats.exists())

    def test_runtime_path_conflict_leaves_helpers_and_services_untouched(self):
        self.stats.symlink_to(self.install_root / "not-managed")
        self.assertNotEqual(self.change["_change_source_daemon"](True), 0)
        self.assert_helpers(False)
        self.assertTrue(self.stats.is_symlink())
        self.assertFalse(self.state.exists())
        self.assertFalse(any(command[-1] in ("disable", "restore")
                             for command in self.calls))

    def test_service_ownership_failure_prevents_changes(self):
        self.failures[("auto-cpufreq-remove.sh", "--source", "--check")] = 1
        self.assertNotEqual(self.change["_change_source_daemon"](True), 0)
        self.assert_helpers(False)
        self.assertEqual(self.calls, [("auto-cpufreq-remove.sh", "--source", "--check")])

    def write_intent(self, state):
        self.intent.write_text(f"{state}\n")
        self.intent.chmod(0o600)

    def test_migration_deploy_preserves_requested_daemon_state(self):
        for state in ("enabled-active", "enabled-inactive", "disabled-active", "disabled-inactive"):
            with self.subTest(state=state):
                self.write_intent(state)
                self.assertEqual(self.change["_change_source_daemon"](
                    True, state=state, preserve_runtime=True), 0)
                self.assertEqual(self.calls[-1], ("auto-cpufreq-install.sh", "--source", "--state", state))
                self.assertEqual(self.intent.read_text(), f"{state}\n")
                self.assertEqual(self.change["_change_source_daemon"](False), 0)
                self.assertFalse(self.intent.exists())

    def test_disabled_inactive_legacy_daemon_does_not_mask_power_services(self):
        self.write_intent("disabled-inactive")
        self.assertEqual(self.change["_change_source_daemon"](
            True, state="disabled-inactive", preserve_runtime=True, disable_power=False), 0)
        self.assertFalse(self.state.exists())
        self.assertNotIn(("auto-cpufreq-power-state.sh", "disable"), self.calls)
        self.assertEqual(self.calls[-1], ("auto-cpufreq-install.sh", "--source", "--state", "disabled-inactive"))
        self.assertEqual(self.change["_change_source_daemon"](False), 0)
        self.assertFalse(self.intent.exists())
        self.assert_helpers(False)

    def test_failed_migration_preserves_runtime_and_intent(self):
        self.write_intent("enabled-active")
        self.override.write_text("previous override")
        self.stats.write_text("previous stats")
        source_script = self.source_script

        def fail_after_start(name, *args):
            if (name, *args) == ("auto-cpufreq-install.sh", "--source", "--state", "enabled-active"):
                self.stats.write_text("failed daemon output")
                return 1
            return source_script(name, *args)

        self.change["_source_script"] = fail_after_start
        self.assertEqual(self.change["_change_source_daemon"](True, preserve_runtime=True), 1)
        self.assertEqual(self.override.read_text(), "previous override")
        self.assertEqual(self.stats.read_text(), "previous stats")
        self.assertEqual(self.intent.read_text(), "enabled-active\n")
        self.assert_helpers(False)
        self.assertFalse(self.state.exists())

    def test_rollback_uses_candidate_management_scripts_and_old_templates(self):
        old_share = self.root / "old-share"
        old_scripts = old_share / "scripts"
        shutil.copytree(self.scripts, old_scripts)
        (old_scripts / "auto-cpufreq-remove.sh").write_text("old remove helper")
        self.write_intent("enabled-active")
        calls = Mock(return_value=0)
        self.change["call"] = calls
        self.assertEqual(self.change["_change_source_daemon"](
            True, state="enabled-active", preserve_runtime=True, scripts_dir=self.scripts,
            template_share=old_share), 0)
        self.assertEqual((self.public / "auto-cpufreq-remove").read_text(), "old remove helper")
        for args, _ in calls.call_args_list:
            self.assertEqual(Path(args[0][1]).parent, self.scripts)
        self.assertEqual(calls.call_args.args[0][2:], ["--source", "--state", "enabled-active", "--share-dir", str(old_share)])

    def test_explicit_removal_cancels_pending_intent_even_if_service_absent(self):
        self.write_intent("enabled-active")
        self.assertEqual(self.change["_change_source_daemon"](False), 0)
        self.assertFalse(self.intent.exists())
        self.assert_helpers(False)
        self.assertEqual(self.calls, [("auto-cpufreq-remove.sh", "--source", "--check")])

    def test_failed_explicit_remove_leaves_absent_intent_for_next_retry(self):
        self.assertEqual(self.change["_change_source_daemon"](True), 0)
        self.write_intent("enabled-active")
        self.failures[("auto-cpufreq-remove.sh", "--source")] = 1
        self.assertNotEqual(self.change["_change_source_daemon"](False), 0)
        self.assertEqual(self.intent.read_text(), "absent\n")
        self.assertEqual(stat.S_IMODE(self.intent.stat().st_mode), 0o600)
        self.assert_helpers(True)
        self.assertTrue(self.state.exists())
        self.failures.clear()
        self.assertEqual(self.change["_change_source_daemon"](False), 0)
        self.assertFalse(self.intent.exists())

    def test_explicit_remove_cancels_intent_even_on_preflight_conflict(self):
        self.write_intent("enabled-active")
        helper = self.public / "auto-cpufreq-remove"
        helper.write_text("different helper")
        self.assertNotEqual(self.change["_change_source_daemon"](False), 0)
        self.assertEqual(self.intent.read_text(), "absent\n")
        self.assertEqual(helper.read_text(), "different helper")
        self.assertFalse(self.calls)

    def test_unmanaged_intent_is_not_overwritten(self):
        self.intent.symlink_to(self.stats)
        self.assertNotEqual(self.change["_change_source_daemon"](False), 0)
        self.assertTrue(self.intent.is_symlink())
        self.assertFalse(self.calls)
        self.intent.unlink()
        self.write_intent("invalid")
        self.assertNotEqual(self.change["_change_source_daemon"](True), 0)
        self.assertEqual(self.intent.read_text(), "invalid\n")
        self.assertFalse(self.calls)

    def test_lock_conflict_and_stale_generation_never_change_services(self):
        old = self.install_root / "releases/old/venv"
        new = self.install_root / "releases/new/venv"
        old.mkdir(parents=True)
        new.mkdir(parents=True)
        (self.install_root / "current").symlink_to(new.parent)
        self.change["SOURCE_PACKAGE_FILE"] = old / "core.py"
        change = Mock(return_value=0)
        self.change["_change_source_daemon"] = change
        self.assertTrue(self.change["is_source_installation"]())
        self.lock.mkdir()
        fd = os.open(self.lock, os.O_RDONLY)
        try:
            flock(fd, LOCK_EX | LOCK_NB)
            self.assertEqual(self.change["_source_daemon_operation"](False), 1)
        finally:
            os.close(fd)
        self.assertEqual(self.change["_source_daemon_operation"](False), 1)
        change.assert_not_called()
        self.change["SOURCE_PACKAGE_FILE"] = new / "core.py"
        self.assertEqual(self.change["_source_daemon_operation"](False), 0)
        change.assert_called_once_with(False)


if __name__ == "__main__":
    unittest.main()
