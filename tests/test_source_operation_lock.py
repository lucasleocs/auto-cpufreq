"""Source operation coordination with real flock contention in temporary directories."""
import ast
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_source_daemon_lifecycle as fixtures


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "auto_cpufreq/bin/auto_cpufreq.py"


def functions(file, names, **namespace):
    tree = ast.parse(file.read_text())
    tree.body = [node for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name in names]
    exec(compile(tree, str(file), "exec"), namespace)
    return namespace


class OperationLockTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SourceDaemonTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ns = self.fixture.change
        self.lock = self.fixture.lock
        venv = self.fixture.install_root / "venv"
        venv.mkdir()
        self.ns["SOURCE_PACKAGE_FILE"] = venv / "core.py"

    def acquire(self):
        return self.ns["acquire_source_operation_lock"]()

    def bash_lock(self, **kwargs):
        script = (ROOT / "auto-cpufreq-installer").read_text()
        lock_function = script.split("function acquire_operation_lock {", 1)[1].split(
            "function path_exists", 1)[0]
        secure_directory = script.split("function secure_directory {", 1)[1].split(
            "function managed_release_path", 1)[0]
        command = (
            "function acquire_operation_lock {" + lock_function
            + "function secure_directory {" + secure_directory
            + "\nOPERATION_LOCK_DIR=" + shlex.quote(str(self.lock))
            + """
stat() {
    if [ "$1" = -Lc ] && [ "$2" = '%u' ]; then echo 0
    else command stat "$@"; fi
}
acquire_operation_lock
"""
        )
        return subprocess.run(["bash", "-c", command], capture_output=True, text=True, **kwargs)

    def test_shared_lock_allows_child_but_excludes_independent_installer(self):
        fd = self.acquire()
        try:
            args = self.ns["_source_lock_args"](fd)
            child = self.bash_lock(**args)
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            independent = self.bash_lock()
            self.assertNotEqual(independent.returncode, 0)
            self.assertIn("Another auto-cpufreq", independent.stdout)

            # Duplicate the same open description, emulating the CLI child.
            inherited = os.dup(fd)
            with patch.dict(os.environ, AUTO_CPUFREQ_LOCK_FD=str(inherited)):
                self.assertEqual(self.acquire(), inherited)
                self.assertFalse(os.get_inheritable(inherited))
                self.assertNotIn("AUTO_CPUFREQ_LOCK_FD", os.environ)
            os.close(inherited)
            with self.assertRaises(BlockingIOError):
                self.acquire()
        finally:
            os.close(fd)
        self.assertEqual(self.bash_lock().returncode, 0)

    def test_inherited_descriptor_cannot_bypass_lock_or_point_elsewhere(self):
        fd = self.acquire()
        other = os.open(self.fixture.root, os.O_RDONLY | os.O_DIRECTORY)
        independent = os.open(self.lock, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for candidate in (other, independent):
                with self.subTest(candidate=candidate):
                    self.assertNotEqual(self.bash_lock(
                        **self.ns["_source_lock_args"](candidate)).returncode, 0)
            # An unrelated valid descriptor is not the source lock.
            with patch.dict(os.environ, AUTO_CPUFREQ_LOCK_FD=str(other)):
                with self.assertRaises(PermissionError):
                    self.acquire()
        finally:
            for descriptor in (other, independent, fd):
                os.close(descriptor)

    def test_older_download_is_rejected_before_daemon_changes(self):
        fd = self.acquire()
        try:
            with tempfile.TemporaryDirectory() as directory:
                before_install = Mock(return_value=True)
                run = Mock(return_value=SimpleNamespace(returncode=0))
                installer = Path(directory) / "auto-cpufreq-installer"
                installer.write_text("#!/bin/bash\n")
                self.ns.update(run=run, GITHUB="https://example.invalid/auto-cpufreq")
                self.ns["Path"] = Path
                update = self.ns["_install_update_from_staging"]
                self.assertFalse(update(directory, "v3.2.1", before_install, fd))
                before_install.assert_not_called()
                self.assertEqual(run.call_count, 4)

                installer.write_text("#!/bin/bash\n# auto-cpufreq-update-lock-v1\n")
                self.assertTrue(update(directory, "v3.2.1", before_install, fd))
                before_install.assert_called_once_with()
                self.assertEqual(run.call_args.kwargs["pass_fds"], (fd,))
                self.assertEqual(run.call_args.kwargs["env"]["AUTO_CPUFREQ_LOCK_FD"], str(fd))
                self.assertNotEqual(self.bash_lock().returncode, 0)
        finally:
            os.close(fd)

    def test_live_process_recognition_excludes_own_and_unrelated_processes(self):
        path = self.fixture.install_root / "venv/bin"
        source = [str(path / "python"), str(path / "auto-cpufreq"), "--live"]
        unrelated = ["/usr/bin/python", str(path / "auto-cpufreq"), "--live"]
        processes = [SimpleNamespace(pid=os.getpid(), cmdline=lambda: source),
                     SimpleNamespace(pid=1, cmdline=lambda: unrelated)]
        psutil = SimpleNamespace(process_iter=lambda: processes)
        live_is_running = functions(fixtures.CORE, {"source_live_is_running"}, os=os,
                                    Path=Path, psutil=psutil,
                                    SOURCE_INSTALL_ROOT=self.fixture.install_root)["source_live_is_running"]
        self.assertFalse(live_is_running())
        processes.append(SimpleNamespace(pid=1, cmdline=lambda: source))
        self.assertTrue(live_is_running())
        self.ns["source_live_is_running"] = live_is_running
        with self.assertRaisesRegex(RuntimeError, "--live is running"):
            self.acquire()

    def test_cli_lock_lasts_until_context_closes(self):
        context = SimpleNamespace(call_on_close=Mock())
        click = SimpleNamespace(get_current_context=lambda: context)
        namespace = functions(CLI, {"_lock_source_command"}, os=os, click=click,
                              is_source_installation=lambda: True,
                              acquire_source_operation_lock=self.acquire)
        fd = namespace["_lock_source_command"]()
        try:
            self.assertIsInstance(fd, int)
            self.assertNotEqual(self.bash_lock().returncode, 0)
            context.call_on_close.assert_called_once()
        finally:
            context.call_on_close.call_args.args[0]()
        self.assertEqual(self.bash_lock().returncode, 0)

    def test_live_refuses_stopped_or_pending_daemon(self):
        source_script = Mock(return_value=0)
        click = SimpleNamespace(ClickException=RuntimeError)
        namespace = functions(CLI, {"_check_source_live_daemon"}, os=os, click=click,
                              _source_script=source_script,
                              SOURCE_INSTALL_ROOT=self.fixture.install_root)
        check = namespace["_check_source_live_daemon"]
        marker = "/usr/local/bin/auto-cpufreq-remove"
        for status, marker_exists, refused in ((0, False, False), (10, False, True),
                                                (0, True, True), (1, False, True)):
            with self.subTest(status=status, marker_exists=marker_exists):
                source_script.return_value = status
                with patch.object(os.path, "lexists", side_effect=lambda path: path == marker and marker_exists):
                    if refused:
                        with self.assertRaises(click.ClickException):
                            check()
                    else:
                        check()


if __name__ == "__main__":
    unittest.main()
